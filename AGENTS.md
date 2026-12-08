# Router workspace notes

- Python 3.11+; install runtime dependencies with `python -m pip install -r requirements.txt`.
- Keep project context in `projects/<name>/`. Router reads these files and does not update them.
- Use `read-only` mode for source workspaces. Workspace-write runs require a separate `write_workspace` configured in `project.yaml`.
- Keep reusable skill guidance in `.agents/skills/<name>/SKILL.md`.
- Run tests with `python -m unittest discover -s tests`.
- Do not use Codex CLI sandbox bypass options. Never point `write_workspace` at the only copy of engineering source files.
