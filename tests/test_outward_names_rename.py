"""Owner ruling 10.12.2026: the app is "Nećeš, razbojnice", never "cjena".

Retailers see our User-Agent strings and API users see the OpenAPI document,
so neither may carry the old working name.
"""

import importlib.util
import pathlib

from crawler.store.locator import LocatorHttp

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _konzum_facts():
    spec = importlib.util.spec_from_file_location(
        "konzum_facts", ROOT / "scripts" / "konzum_facts.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_outward_user_agents_do_not_name_cjena():
    for ua in (LocatorHttp.USER_AGENT, _konzum_facts().USER_AGENT):
        assert "cjena" not in ua.lower(), ua
        assert "razbojnice" in ua.lower(), ua


def test_openapi_labels_do_not_name_cjena():
    """Title, tags and summaries are the API's visible labels.

    Endpoint descriptions still name internal identifiers (schema ``cjena``,
    issue refs ``cjena-hr#N``); those move in the stage-2 rename.
    """
    from service.main import app

    doc = app.openapi()
    labels = [doc["info"]["title"], doc["info"].get("description", "")]
    for ops in doc["paths"].values():
        for op in ops.values():
            labels += op.get("tags", []) + [op.get("summary", "")]
    assert not [x for x in labels if "cjena" in x.lower()]
