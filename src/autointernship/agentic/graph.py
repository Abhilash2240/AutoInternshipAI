"""Phase 2: LangGraph StateGraph Supervisor orchestrating specialists with bounded concurrency and classic fallback."""

from __future__ import annotations

import concurrent.futures
import operator
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy import select

from autointernship.agentic.control import AgenticController
from autointernship.agentic.schemas import BudgetConfig
from autointernship.agentic.specialists import (
    run_fit_judge,
    run_interview_coach,
    run_outreach_planner,
    run_resume_strategist,
    run_verifier_critic,
)
from autointernship.agents.evaluation import JobEvaluationAgent
from autointernship.config import Settings, load_filters
from autointernship.db import Database
from autointernship.models import JobEvaluation, JobPosting
from autointernship.orchestrator import PipelineOrchestrator
from autointernship.tools import ToolRegistry


class SupervisorState(TypedDict, total=False):
    max_companies: int
    top_n: int
    include_remote_apis: bool
    include_careerpilot: bool
    generate_cover_letters: bool
    job_ids: list[int]
    discovery_result: dict[str, Any]
    fit_verdicts: Annotated[list[dict[str, Any]], operator.add]
    prepared_items: Annotated[list[dict[str, Any]], operator.add]
    outreach_plans: list[dict[str, Any]]
    interview_plans: list[dict[str, Any]]
    agent_decisions_summary: list[dict[str, Any]]
    likely_reject_items: list[dict[str, Any]]
    degraded_to_classic: bool
    degraded_reasons: list[str]
    human_gates: list[str]


def build_supervisor_graph(registry: ToolRegistry, ctrl: AgenticController):
    """Compile the LangGraph multi-agent Supervisor -> Specialists workflow."""

    def discover_node(state: SupervisorState) -> dict[str, Any]:
        disc = registry.invoke(
            "fetch_jobs",
            {
                "max_companies": state.get("max_companies", 0),
                "verify_urls": False,
                "include_remote_apis": state.get("include_remote_apis", False),
                "include_careerpilot": state.get("include_careerpilot", True),
            },
        )
        JobEvaluationAgent(db=registry.db, settings=registry.settings).run(reevaluate=False, use_llm=False)

        target_ids = list(state.get("job_ids") or [])
        if not target_ids:
            with registry.db.session() as sess:
                rows = (
                    sess.execute(
                        select(JobPosting.id)
                        .join(JobEvaluation)
                        .where(JobPosting.is_active.is_(True))
                        .order_by(JobEvaluation.eligible.desc(), JobEvaluation.match_score.desc(), JobPosting.id.asc())
                        .limit(max(state.get("top_n", 10), 10))
                    )
                    .scalars()
                    .all()
                )
                target_ids = list(rows)
        ctrl.trace("supervisor", "discover_complete", {"target_job_count": len(target_ids)})
        return {"discovery_result": disc, "job_ids": target_ids}

    def evaluate_node(state: SupervisorState) -> dict[str, Any]:
        jids = list(state.get("job_ids") or [])
        verdicts: list[dict[str, Any]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=ctrl.budget.max_parallel_agents) as pool:
            futs = [pool.submit(run_fit_judge, jid, registry, ctrl) for jid in jids]
            for fut in futs:
                verdicts.append(fut.result())
        verdicts.sort(key=lambda x: (-int(x["eligible"]), -float(x["final_score"]), x["job_id"]))
        ctrl.trace("supervisor", "evaluate_complete", {"count": len(verdicts)})
        return {"fit_verdicts": verdicts}

    def prepare_node(state: SupervisorState) -> dict[str, Any]:
        top_n = int(state.get("top_n", 10))
        eligible_verdicts = [
            v for v in state.get("fit_verdicts", [])
            if v.get("eligible") and v.get("recommendation") in ("APPLY", "VERIFY_MANUALLY", "MAYBE")
        ][:top_n]

        apply_verdicts = [v for v in eligible_verdicts if v.get("recommendation") == "APPLY"]
        prepared: list[dict[str, Any]] = []
        outreach_plans: list[dict[str, Any]] = []
        interview_plans: list[dict[str, Any]] = []
        decisions: list[dict[str, Any]] = []
        human_gates: list[str] = []

        def _prep_one(v: dict[str, Any]) -> dict[str, Any]:
            jid = v["job_id"]
            job = registry.invoke("get_job", {"job_id": jid})
            strat = run_resume_strategist(jid, registry, ctrl)
            # Independent critic verification on summary used
            summary_txt = strat["artifact"].get("summary_used", "")
            critic = run_verifier_critic("resume_summary", summary_txt, jid, registry, ctrl, job["company"], job["title"])
            if not critic["passed"]:
                # Fall back cleanly to classic deterministic resume
                art = registry.invoke("tailor_resume", {"job_id": jid})
                strat["artifact"] = art
                strat["mode_used"] = "classic_verifier_fallback"

            cl_data: dict[str, Any] = {}
            if state.get("generate_cover_letters", False):
                cl_data = registry.invoke("generate_cover_letter", {"job_id": jid})
                cl_audit = run_verifier_critic("cover_letter", cl_data["content"], jid, registry, ctrl, job["company"], job["title"])
                if not cl_audit["passed"]:
                    cl_data["critic_passed"] = False

            registry.invoke("update_tracker", {"job_id": jid, "status": "Resume Prepared"})
            return {"verdict": v, "job": job, "resume": strat, "critic": critic, "cover_letter": cl_data}

        with concurrent.futures.ThreadPoolExecutor(max_workers=ctrl.budget.max_parallel_agents) as pool:
            futs = [pool.submit(_prep_one, v) for v in apply_verdicts]
            for fut in futs:
                item = fut.result()
                prepared.append(item)
                jid = item["job"]["job_id"]
                decisions.append(
                    {
                        "job_id": jid,
                        "company": item["job"]["company"],
                        "title": item["job"]["title"],
                        "fit_score": item["verdict"]["final_score"],
                        "track": item["resume"]["artifact"]["track"],
                        "ats_coverage": item["resume"]["coverage"]["coverage_percent"],
                        "mode_used": item["verdict"]["mode_used"],
                        "reasons": (item["verdict"].get("verdict") or {}).get("reasons", []),
                    }
                )
                human_gates.append(f"Review & manually submit {item['job']['company']} — {item['job']['title']} (job {jid}); drafts never auto-send.")
                outreach_plans.append(run_outreach_planner(jid, registry, ctrl, create_drafts=False))
                interview_plans.append(run_interview_coach(jid, registry, ctrl))

        for v in eligible_verdicts:
            if v.get("recommendation") == "VERIFY_MANUALLY":
                human_gates.append(f"Confirm batch/graduation year manually for job {v['job_id']} before preparing outreach.")

        likely_reject_items: list[dict[str, Any]] = []
        for v in state.get("fit_verdicts", []):
            if v.get("recommendation") == "LIKELY_REJECT":
                job_info = registry.invoke("get_job", {"job_id": v["job_id"]})
                likely_reject_items.append(
                    {
                        "job_id": v["job_id"],
                        "company": job_info.get("company", ""),
                        "title": job_info.get("title", ""),
                        "apply_url": job_info.get("apply_url", ""),
                        "fit_score": v.get("final_score", 0.0),
                        "likely_reject_quote": v.get("likely_reject_quote", ""),
                    }
                )

        return {
            "prepared_items": prepared,
            "outreach_plans": outreach_plans,
            "interview_plans": interview_plans,
            "agent_decisions_summary": decisions,
            "likely_reject_items": likely_reject_items,
            "human_gates": human_gates,
        }

    def report_node(state: SupervisorState) -> dict[str, Any]:
        degraded = bool(ctrl.degraded_reasons)
        ctrl.trace(
            "supervisor",
            "run_finished",
            {
                "calls_used": ctrl.calls_used,
                "tokens_used": ctrl.tokens_used,
                "cache_hits": ctrl.cache_hits,
                "degraded": degraded,
            },
        )
        return {
            "degraded_to_classic": degraded,
            "degraded_reasons": list(ctrl.degraded_reasons),
        }

    g = StateGraph(SupervisorState)
    g.add_node("discover", discover_node)
    g.add_node("evaluate", evaluate_node)
    g.add_node("prepare", prepare_node)
    g.add_node("report", report_node)

    g.add_edge(START, "discover")
    g.add_edge("discover", "evaluate")
    g.add_edge("evaluate", "prepare")
    g.add_edge("prepare", "report")
    g.add_edge("report", END)
    return g.compile()


class AgenticPipelineRunner:
    """Runs LangGraph supervisor with guaranteed automatic fallback to classic orchestrator on fatal error."""

    def __init__(
        self,
        settings: Settings | None = None,
        db: Database | None = None,
        llm: Any | None = None,
        budget: BudgetConfig | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.db = db or Database(settings=self.settings)
        self.db.init_db()
        self.registry = ToolRegistry(settings=self.settings, db=self.db)
        self.ctrl = AgenticController(settings=self.settings, llm=llm, budget=budget)
        self.graph = build_supervisor_graph(self.registry, self.ctrl)

    def run(
        self,
        top_n: int = 10,
        max_companies: int = 0,
        job_ids: list[int] | None = None,
        include_remote_apis: bool = False,
        include_careerpilot: bool = True,
        generate_cover_letters: bool = False,
    ) -> dict[str, Any]:
        try:
            final_state = self.graph.invoke(
                {
                    "top_n": top_n,
                    "max_companies": max_companies,
                    "job_ids": job_ids or [],
                    "include_remote_apis": include_remote_apis,
                    "include_careerpilot": include_careerpilot,
                    "generate_cover_letters": generate_cover_letters,
                    "fit_verdicts": [],
                    "prepared_items": [],
                }
            )
            return {
                "ok": True,
                "mode": "agentic",
                "degraded_to_classic": bool(final_state.get("degraded_to_classic")),
                "degraded_reasons": final_state.get("degraded_reasons", []),
                "calls_used": self.ctrl.calls_used,
                "tokens_used": self.ctrl.tokens_used,
                "cache_hits": self.ctrl.cache_hits,
                "trace_path": str(self.ctrl.trace_path),
                "fit_verdicts": final_state.get("fit_verdicts", []),
                "prepared_items": final_state.get("prepared_items", []),
                "agent_decisions_summary": final_state.get("agent_decisions_summary", []),
                "likely_reject_items": final_state.get("likely_reject_items", []),
                "outreach_plans": final_state.get("outreach_plans", []),
                "interview_plans": final_state.get("interview_plans", []),
                "human_gates": final_state.get("human_gates", []),
            }
        except Exception as exc:
            # Guarantee graceful degradation to classic deterministic pipeline
            self.ctrl.trace("supervisor", "fatal_fallback_to_classic", {"error": str(exc)})
            classic = PipelineOrchestrator(db=self.db, settings=self.settings).run_pipeline(
                top_n=top_n,
                max_companies=max_companies,
                use_llm=False,
                open_forms=False,
                generate_cover_letters=generate_cover_letters,
            )
            return {
                "ok": True,
                "mode": "classic_fallback",
                "degraded_to_classic": True,
                "degraded_reasons": [f"Fatal agentic error downgraded cleanly to classic: {exc}"],
                "classic_result": classic,
                "trace_path": str(self.ctrl.trace_path),
            }
