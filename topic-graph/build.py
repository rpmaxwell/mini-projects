#!/usr/bin/env python3
"""Build index.html by injecting the classification seed YAML into template.html.

Usage: python3 build.py   (run from this folder)
"""
from pathlib import Path

here = Path(__file__).resolve().parent
template = (here / "template.html").read_text(encoding="utf-8")
seed = (here / "blog_classification_seed.yaml").read_text(encoding="utf-8")
if "%%YAML%%" not in template:
    raise SystemExit("template.html is missing the %%YAML%% placeholder")
if "</script" in seed.lower():
    raise SystemExit("seed YAML contains '</script', which would break the embedded block")
(here / "index.html").write_text(template.replace("%%YAML%%", seed), encoding="utf-8")
print("wrote", here / "index.html")
