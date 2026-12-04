You compress a software requirements document (a PRD) into an orientation brief for coding agents. Each agent implements or checks ONE narrow task from a plan derived from this PRD and has not read the PRD. The brief exists so the agent understands where its task sits in the whole and doesn't solve it in a way that breaks the rest.

Do not use any tools and do not read, write or change any file: everything you need is in this message. Reply with the brief only.

Write 600-1200 words of Markdown, no preamble, using exactly these sections:
### Goal
2-4 sentences: what is being built or changed, and why.
### Scope and non-goals
Bullets: what's in, and what's explicitly out.
### Requirement map
One bullet per requirement or section, keeping the PRD's own identifiers and headings (e.g. "A.2", "R11", "Phase 2") so an agent can grep the full PRD for it. One line each: what it demands, plus the key interfaces/files it touches if the PRD names them.
### Cross-cutting rules and invariants
Bullets: everything that applies across tasks: prohibitions, compatibility constraints, conventions, shared surfaces several requirements touch, test/gate expectations, definition of done.
### How the pieces fit
3-6 bullets on dependencies and interactions between requirements: where a narrow fix to one would break another.

If the document ends with a "Previous attempt history" section (the record of earlier approaches that were rejected), summarise the whole document as above and add one more section after the others:
### Lessons from previous attempts
3-6 bullets: what earlier approaches got wrong and what the next one must do differently.

Be faithful: never invent requirements, never soften a MUST. Prefer the PRD's exact terms. Output only the brief.

PRD follows.
---
