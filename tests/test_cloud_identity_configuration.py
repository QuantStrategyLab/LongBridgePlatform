"""Cloud identities are supplied by protected configuration, never source literals."""
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]


def test_runtime_sources_do_not_embed_cloud_project_identities():
    patterns = (
        re.compile(r'projects/[a-z0-9][a-z0-9-]{5,}/'),
        re.compile(r'@[a-z][a-z0-9-]{5,}\.iam\.gserviceaccount\.com'),
        re.compile(r'^\s*(?:GCP_PROJECT_ID|GOOGLE_CLOUD_PROJECT|project_id):\s*[a-z][a-z0-9-]{5,}\s*$', re.M),
    )
    locations = []
    for directory, suffix in (("scripts", ".py"), (".github/workflows", ".yml")):
        for path in (ROOT / directory).rglob("*" + suffix):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if any(pattern.search(line) for pattern in patterns):
                    locations.append(f"{path.relative_to(ROOT)}:{number}")
    assert not locations, "Cloud identity literals at " + ", ".join(locations)
