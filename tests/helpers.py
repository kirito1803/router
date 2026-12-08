from pathlib import Path
from tempfile import TemporaryDirectory

import yaml


class ProjectFixture:
    def __init__(self):
        self.temporary = TemporaryDirectory(prefix="router-test-")
        self.root = Path(self.temporary.name)
        self.projects = self.root / "projects"
        self.project_dir = self.projects / "demo"
        self.source = self.root / "source"
        self.write = self.root / "write-copy"
        self.project_dir.mkdir(parents=True)
        self.source.mkdir()
        self.write.mkdir()
        metadata = {
            "name": "demo",
            "description": "Test engineering project",
            "workspace": str(self.source),
            "write_workspace": str(self.write),
            "constraints": ["Preserve the source workspace."],
        }
        (self.project_dir / "project.yaml").write_text(yaml.safe_dump(metadata), encoding="utf-8")
        (self.project_dir / "context.md").write_text(
            "# Approved context\n\nThe alpha bracket uses a 12 mm interface and is reviewed before release.\n",
            encoding="utf-8",
        )

    def close(self):
        self.temporary.cleanup()
