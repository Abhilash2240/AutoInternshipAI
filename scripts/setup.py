"""Initialize private configuration files from tracked *.example.json templates."""

from __future__ import annotations

import shutil
from pathlib import Path


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    pairs = [
        (root / ".env.example", root / ".env"),
        (root / "config" / "sources.example.json", root / "config" / "sources.json"),
        (root / "config" / "output.example.json", root / "config" / "output.json"),
        (root / "profile" / "profile.example.json", root / "profile" / "profile.json"),
        (root / "profile" / "filters.example.json", root / "profile" / "filters.json"),
        (root / "profile" / "skills_self_assessed.example.json", root / "profile" / "skills_self_assessed.json"),
        (root / "profile" / "master_resume_facts.example.json", root / "profile" / "master_resume_facts.json"),
    ]
    for src, dst in pairs:
        if not src.exists():
            print(f"[SKIP] Missing template: {src}")
            continue
        if dst.exists():
            print(f"[KEEP] Already exists (not overwritten): {dst.relative_to(root)}")
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            print(f"[COPY] {src.relative_to(root)} -> {dst.relative_to(root)}")

    tpl_src = root / "templates" / "resume.tex.j2"
    tpl_dst = root / "profile" / "templates" / "resume.tex.j2"
    if tpl_src.exists() and not tpl_dst.exists():
        tpl_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(tpl_src, tpl_dst)
        print(f"[COPY] {tpl_src.relative_to(root)} -> {tpl_dst.relative_to(root)}")

    print("\nNext steps:")
    print("1. Edit .env with your GROQ_API_KEY / GEMINI_API_KEY (optional for classic mode).")
    print("2. Edit profile/profile.json, profile/filters.json, and profile/master_resume_facts.json with your real facts.")
    print("3. Run: python -m autointernship doctor")


if __name__ == "__main__":
    main()
