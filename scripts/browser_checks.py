"""Offline-only real-Chrome dashboard checks and screenshot evidence.

Requires: uv sync --locked --group browser, plus a server in OFFLINE mode, e.g.
    GEMINI_API_KEY= GOOGLE_API_KEY= OPENAI_API_KEY= .venv/bin/python -m uvicorn app.main:app --port 8001
    ./run.sh browser-test --url http://127.0.0.1:8001

Non-destructive: the sample folder is indexed into a temporary ``cba-browser-*`` repository,
so a live-provider index of ``sample_repo`` is never replaced with offline annotations.
Uses an isolated browser profile, never the user's existing Chrome profile.
"""

import argparse
import json
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from app.db import Database
from app.settings import PROJECT_ROOT, Settings

SAMPLE_UNITS = 132  # sample_repo units (all languages); keep in sync with tests/test_parsing.py


def cleanup_repository(name: str, settings: Settings) -> None:
    if not name.startswith("cba-browser-"):
        raise ValueError("Refusing to clean up a non-test repository.")
    with Database(settings).connect() as conn:
        conn.execute("DELETE FROM assistant.repositories WHERE name = %s", (name,))
    root = settings.data_dir / "uploads" / name
    if root.is_dir():
        shutil.rmtree(root)


def box(page, selector: str) -> dict:
    # Wait for one rendered frame so a just-changed grid track is measured after layout.
    page.evaluate("() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    return page.locator(selector).bounding_box()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    base = args.url.rstrip("/")
    output = PROJECT_ROOT / "reports"
    output.mkdir(exist_ok=True)
    checks: dict[str, bool] = {}
    created: list[str] = []
    settings = Settings()
    errors: list[str] = []
    external: list[str] = []
    sample = f"cba-browser-sample-{uuid4().hex[:8]}"
    with sync_playwright() as playwright:
        # Use the already installed Chrome; no Node/npm or browser download is needed.
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce", color_scheme="light")
        context.grant_permissions(["clipboard-read", "clipboard-write"], origin=base)
        health = context.request.get(base + "/api/health").json()
        if health["configured_provider"] != "offline":
            browser.close()
            raise SystemExit("Browser checks require an offline-mode server to avoid billable API calls (see --help).")
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        # The simulated 502 below is expected to log one resource error; anything else fails.
        page.on("console", lambda message: errors.append(message.text) if message.type == "error" and "status of 502" not in message.text else None)
        page.on("request", lambda request: external.append(request.url) if urlsplit(request.url).netloc != urlsplit(base).netloc else None)
        try:
            seeded = context.request.post(base + "/api/ingest", data={"folder": "sample_repo", "name": sample})
            assert seeded.status == 200, seeded.text()
            created.append(sample)

            page.goto(base, wait_until="networkidle")
            page.evaluate("localStorage.clear()")
            page.reload(wait_until="networkidle")
            expect(page.locator("#db-status")).to_have_text("Ready")
            expect(page.locator("#offline-banner")).to_be_visible()
            expect(page.locator("body")).to_have_css("font-size", "16px")
            assert page.evaluate("getComputedStyle(document.getElementById('question')).fontSize") == "17px"
            # Standard UI scale: 15px controls/tabs, 15px code, nothing visible below 13px.
            sizes = page.evaluate("""() => Object.fromEntries(['.btn', '.tab', '.control', '.statusbar', '.fineprint']
                .map((s) => [s, parseFloat(getComputedStyle(document.querySelector('.app ' + s)).fontSize)]))""")
            assert sizes[".btn"] == sizes[".tab"] == sizes[".control"] == 15, sizes
            assert min(sizes.values()) >= 13, sizes
            checks["standard_16px_base_type_scale"] = True
            left, right = box(page, "#pane-left"), box(page, "#inspector")
            # The inspector floats as a card with a 0.75rem (12px) margin, so tops differ by at most that.
            assert left["x"] + left["width"] <= right["x"] and abs(left["y"] - right["y"]) <= 13
            checks["side_by_side_panes_by_default"] = True
            # Everyday mode: developer controls are hidden until switched on.
            for selector in ("#top-k", "#copy-curl", '#inspector-tabs [data-tab="json"]', "#status-last", "#route-state"):
                expect(page.locator(selector)).to_be_hidden()
            expect(page.locator("#theme-toggle")).to_be_visible()
            expect(page.locator("#theme-toggle")).to_have_attribute("aria-checked", "false")
            page.locator("#theme-toggle").click()
            expect(page.locator("html")).to_have_attribute("data-theme", "dark")
            expect(page.locator("#theme-toggle")).to_have_attribute("aria-checked", "true")
            page.reload(wait_until="networkidle")
            expect(page.locator("html")).to_have_attribute("data-theme", "dark")
            page.locator("#theme-toggle").click()
            expect(page.locator("html")).to_have_attribute("data-theme", "light")
            checks["simple_mode_by_default_and_day_night_toggle_persists"] = True
            page.select_option("#repository-select", sample)
            page.screenshot(path=str(output / "dashboard-desktop.png"))

            page.fill("#question", "Where is HTTP 402 Payment declined handled?")
            with page.expect_response("**/api/ask") as response:
                page.keyboard.press("Control+Enter")
            data = response.value.json()
            assert response.value.status == 200 and data["route"]["vector_column"] == "errors_vector"
            expect(page.locator("#results-area")).to_be_visible()
            expect(page.locator(".lens-chip.chosen")).to_have_count(1)
            expect(page.locator("#searched-column")).to_have_text("errors_vector")
            # Offline token-hash ranking: any retrieved unit that really handles HTTP 402 counts. With the
            # polyglot sample that is charge_order (Python), chargeCart (TypeScript) or the runbook section.
            assert any("402" in hit["source_code"] for hit in data["hits"]), [hit["qualname"] for hit in data["hits"]]
            assert data["answer"]["claims"]
            expect(page.locator("#source-matches .result-row.selected")).to_have_count(1)
            expect(page.locator("#inspector-body .code-lines")).to_be_visible()
            expect(page.locator("#inspector-name")).to_have_text(data["hits"][0]["qualname"])
            checks["auto_route_results_open_in_inspector"] = True

            page.locator('#inspector-tabs [data-tab="errors"]').click()
            expect(page.locator("#inspector-body .prose")).to_be_visible()
            expect(page.locator('#inspector-tabs [data-tab="errors"] .searched')).to_have_count(1)
            page.locator(".citation").first.click()
            expect(page.locator('#inspector-tabs [data-tab="source"]')).to_have_attribute("aria-selected", "true")
            expect(page.locator("#inspector-body .code-lines")).to_be_visible()
            checks["annotation_tabs_and_citation_opens_original_code"] = True
            page.screenshot(path=str(output / "dashboard-search.png"))

            page.locator("#view-menu > summary").click()
            page.locator("#dev-mode").check()
            page.keyboard.press("Escape")
            expect(page.locator("#top-k")).to_be_visible()
            expect(page.locator('#inspector-tabs [data-tab="json"]')).to_be_visible()
            page.locator("#inspector-body").focus()
            page.keyboard.press("j")
            expect(page.locator("#source-matches .result-row").nth(1)).to_have_class("result-row selected")
            page.keyboard.press("k")
            expect(page.locator("#source-matches .result-row").nth(0)).to_have_class("result-row selected")
            page.locator("#inspector-body").focus()
            # Tabs: 1 Code, 2 X-ray, 3 Compare, 4-6 annotations, 7 Vectors, 8 JSON, 9 Log.
            page.keyboard.press("7")
            expect(page.locator("#inspector-body .kv")).to_have_count(3)
            expect(page.locator("#inspector-body .kv").first).to_contain_text(str(health["dimensions"]))
            page.keyboard.press("8")
            expect(page.locator("#inspector-body .pre-block")).to_contain_text('"qualname"')
            page.keyboard.press("9")
            expect(page.locator("#inspector-body .log-table")).to_contain_text("/api/ask")
            checks["developer_tabs_vectors_json_log_and_keyboard"] = True
            page.keyboard.press("1")
            page.locator(".line-number").nth(2).click()
            expect(page.locator(".code-line.highlight")).to_have_count(1)
            assert ".py:" in page.evaluate("navigator.clipboard.readText()")
            page.locator("#copy-curl").click()
            curl = page.evaluate("navigator.clipboard.readText()")
            assert curl.startswith("curl -s -X POST") and "/api/ask" in curl and '"top_k":4' in curl
            checks["copy_line_reference_and_curl"] = True
            page.locator("#inspector").screenshot(path=str(output / "dashboard-source.png"))

            page.select_option("#perspective-select", "architecture")
            page.fill("#top-k", "2")
            with page.expect_response("**/api/ask") as response:
                page.locator("#ask-button").click()
            overridden = response.value.json()
            assert overridden["route"]["source"] == "manual"
            assert overridden["route"]["vector_column"] == "architecture_vector"
            assert len(overridden["hits"]) <= 2
            expect(page.locator("#history-select option")).to_have_count(4)  # label + 2 queries + clear
            checks["manual_lens_override_top_k_and_history"] = True

            # Simulate a provider failure without network errors or billable calls.
            page.route("**/api/ask", lambda route: route.fulfill(
                status=502, content_type="application/json", body=json.dumps({"detail": "Test provider unavailable"})))
            page.locator("#ask-button").click()
            expect(page.locator("#ask-error")).to_contain_text("Test provider unavailable")
            expect(page.locator("#route-state")).to_have_text("failed")
            expect(page.locator(".lens-chip.chosen")).to_have_count(0)
            expect(page.locator("#route-details")).to_be_hidden()
            expect(page.locator("#results-area")).to_be_hidden()
            page.unroute("**/api/ask")
            checks["failed_search_clears_stale_route_and_answer"] = True

            splitter = box(page, "#splitter")
            page.mouse.move(splitter["x"] + 3, splitter["y"] + 200)
            page.mouse.down()
            page.mouse.move(splitter["x"] - 250, splitter["y"] + 200, steps=5)
            page.mouse.up()
            narrowed = box(page, "#pane-left")["width"]
            assert narrowed < left["width"] - 200, (narrowed, left["width"])
            page.reload(wait_until="networkidle")
            assert abs(box(page, "#pane-left")["width"] - narrowed) < 4
            page.keyboard.press("Control+Backslash")
            top, bottom = box(page, "#pane-left"), box(page, "#inspector")
            assert top["y"] + top["height"] <= bottom["y"] and abs(top["x"] - bottom["x"]) <= 13
            page.screenshot(path=str(output / "dashboard-stacked.png"))
            page.keyboard.press("Control+Backslash")
            page.locator("#view-menu > summary").click()
            page.locator("#reset-split").click()
            assert abs(box(page, "#pane-left")["width"] - left["width"]) < 4
            checks["resizable_persisted_split_and_layout_toggle"] = True

            page.locator("#font-inc").click()
            expect(page.locator("#font-size-value")).to_have_text("17 px")
            expect(page.locator("body")).to_have_css("font-size", "17px")
            page.keyboard.press("Escape")
            page.locator("#theme-toggle").click()
            page.reload(wait_until="networkidle")
            expect(page.locator("body")).to_have_css("font-size", "17px")
            assert page.evaluate("document.documentElement.dataset.theme") == "dark"
            expect(page.locator("body")).to_have_css("background-color", "rgb(7, 8, 13)")  # --bg #07080d, CodePrism night theme
            page.select_option("#repository-select", sample)
            page.locator('.view-tabs [data-view="library"]').click()
            page.locator("#library-list .result-row").nth(7).click()
            expect(page.locator("#inspector-body .code-lines")).to_be_visible()
            page.keyboard.press("Escape")
            page.screenshot(path=str(output / "dashboard-dark.png"))
            page.locator("#view-menu > summary").click()
            page.locator("#font-dec").click()
            page.keyboard.press("Escape")
            page.locator("#theme-toggle").click()
            expect(page.locator("html")).to_have_attribute("data-theme", "light")
            expect(page.locator("body")).to_have_css("font-size", "16px")
            checks["text_size_and_theme_controls_persist"] = True

            expect(page.locator("#library-list .result-row")).to_have_count(SAMPLE_UNITS)
            page.fill("#library-filter", "charge_order")
            expect(page.locator("#library-list .result-row")).to_have_count(1)
            page.locator("#library-list .result-row").click()
            expect(page.locator("#inspector-body .code-lines")).to_be_visible()
            expect(page.locator("#inspector-foot")).to_contain_text("Code matches the indexed original")
            checks["library_filter_and_source_inspection"] = True
            page.fill("#library-filter", "not-a-function-in-this-repository")
            expect(page.locator("#library-empty")).to_contain_text("Nothing matches that search")
            checks["library_filter_has_accurate_empty_state"] = True
            page.fill("#library-filter", "")
            page.screenshot(path=str(output / "dashboard-library.png"))

            page.locator("#open-ingest").click()
            page.fill("#folder-path", "sample_repo")
            page.fill("#repo-name", sample)
            with page.expect_response("**/api/ingest") as response:
                page.locator("#ingest-button").click()
            summary = response.value.json()
            assert summary["skipped"] == SAMPLE_UNITS and summary["vectors_generated"] == 0
            expect(page.locator("#ingest-success")).to_be_visible()
            checks["local_folder_ingestion_is_idempotent"] = True

            with tempfile.TemporaryDirectory(prefix="cba-browser-") as directory:
                path = Path(directory)
                (path / "service.py").write_text(
                    'def uploaded_example():\n    """Return a browser safety marker."""\n'
                    '    return "<img src=x onerror=window.__cba_xss=1>"\n', encoding="utf-8",
                )
                page.locator("#tab-upload").click()
                page.locator("#folder-upload").set_input_files(directory)
                expect(page.locator("#upload-selection")).to_contain_text("1 source/doc files")
                with page.expect_response("**/api/ingest-upload") as response:
                    page.locator("#ingest-button").click()
                uploaded = response.value.json()
                assert response.value.status == 200, uploaded
                created.append(uploaded["repository_name"])
                assert uploaded["created"] == 1 and uploaded["vectors_generated"] == 3
                expect(page.locator("#ingest-success")).to_contain_text(uploaded["repository_name"])
                checks["browser_folder_upload_end_to_end"] = True
            page.locator("#close-ingest").click()
            expect(page.locator("#repository-select")).to_have_value(created[-1])
            expect(page.locator("#library-list .result-row")).to_have_count(1)
            page.locator("#library-list .result-row").click()
            expect(page.locator("#inspector-body")).to_contain_text("<img src=x onerror=window.__cba_xss=1>")
            page.keyboard.press("8")
            assert page.evaluate("window.__cba_xss || null") is None
            assert page.locator("#inspector img, #pane-left img").count() == 0
            checks["untrusted_source_is_text_not_html"] = True
            page.select_option("#repository-select", sample)
            expect(page.locator("#library-list .result-row")).to_have_count(SAMPLE_UNITS)
            checks["repository_switching_reloads_library"] = True

            # ---- Map: clicking a service/table highlights every connected function ----
            page.goto(f"{base}/#repo={sample}&view=graph&node=res%3Aredis", wait_until="networkidle")
            expect(page.locator("#graph-panel h3")).to_have_text("Redis")
            graph = context.request.get(f"{base}/api/repos/{sample}/graph").json()
            redis_users = {e["source"] for e in graph["edges"] if e["target"] == "res:redis"}
            expect(page.locator(".graph-node.hl-direct.type-function")).to_have_count(len(redis_users))
            assert page.locator(".graph-node.hl-indirect").count() > 0
            # Real pointer click on an SVG node (Redis is framed with its neighbours after focus).
            page.locator("#graph-fit").click()
            page.locator('.graph-node[data-id="res:redis"]').click()
            expect(page.locator("#graph-panel h3")).to_have_text("Redis")
            page.fill("#graph-search", "payments")
            page.keyboard.press("Enter")
            expect(page.locator("#graph-panel h3")).to_have_text("payments")
            assert "node=table%3Apayments" in page.evaluate("location.hash")
            page.screenshot(path=str(output / "dashboard-map.png"))
            checks["map_click_highlights_connected_functions_and_deep_links"] = True

            # ---- X-ray and side-by-side perspective compare ----
            page.locator("#graph-panel .graph-fn .unit-link", has_text="charge_order").click()
            expect(page.locator("#inspector-name")).to_have_text("charge_order")
            expect(page.locator("#inspector-body .xray-table")).to_be_visible()
            expect(page.locator("#inspector-body .xray-code .code-line.marked").first).to_be_visible()
            page.locator("#inspector").screenshot(path=str(output / "dashboard-xray.png"))
            page.locator('#inspector-tabs [data-tab="compare"]').click()
            expect(page.locator("#inspector-body .compare-col")).to_have_count(3)
            checks["xray_and_perspective_compare_tabs"] = True

            # ---- Shareable function link restores the same function and tab ----
            page.locator("#share-function").click()
            shared = page.evaluate("navigator.clipboard.readText()").splitlines()[-1]
            assert "fn=charge_order" in shared and "tab=compare" in shared, shared
            fresh = context.new_page()
            fresh.goto(shared, wait_until="networkidle")
            expect(fresh.locator("#inspector-name")).to_have_text("charge_order")
            expect(fresh.locator('#inspector-tabs [data-tab="compare"]')).to_have_attribute("aria-selected", "true")
            fresh.close()
            checks["shared_function_link_restores_selection"] = True

            # ---- Playbooks and the auto-generated summary card ----
            page.locator('.view-tabs [data-view="playbooks"]').click()
            expect(page.locator(".playbook").first).to_be_visible()
            page.locator('[data-playbook="incident:redis"] summary').click()
            expect(page.locator('[data-playbook="incident:redis"] .playbook-body')).to_contain_text("Immediate actions")
            page.screenshot(path=str(output / "dashboard-playbooks.png"))
            page.locator('.view-tabs [data-view="library"]').click()
            expect(page.locator("#summary-card .summary-headline")).to_contain_text("functions and")
            page.locator("#summary-card").screenshot(path=str(output / "dashboard-summary.png"))
            checks["playbooks_and_summary_card"] = True

            # ---- Multi-language: TS/Go/Java/Rust functions and Markdown sections are indexed ----
            page.locator('.view-tabs [data-view="library"]').click()
            expect(page.locator("#summary-card")).to_contain_text("Languages")
            for label in ("TypeScript", "Go", "Java", "Rust", "Markdown"):
                expect(page.locator("#summary-card .lang-badge", has_text=label).first).to_be_visible()
            page.fill("#library-filter", "Limiter.Allow")
            expect(page.locator("#library-list .result-row")).to_have_count(1)
            expect(page.locator("#library-list .lang-badge")).to_have_text("Go")
            page.locator("#library-list .result-row").click()
            expect(page.locator("#inspector-path")).to_contain_text("· Go")
            page.locator('#inspector-tabs [data-tab="source"]').click()
            expect(page.locator("#inspector-body .syntax-keyword", has_text="func").first).to_be_visible()
            page.locator('#inspector-tabs [data-tab="xray"]').click()
            expect(page.locator("#inspector-body .xray-table")).to_contain_text("Redis")
            page.fill("#library-filter", "")
            page.goto(f"{base}/#repo={sample}&view=graph&node=res%3Aredis", wait_until="networkidle")
            panel = page.locator("#graph-panel")
            for name in ("loadPriceList", "Limiter.Allow", "authenticate_user"):  # TypeScript, Go, Python
                expect(panel.locator(".unit-link", has_text=name).first).to_be_visible()
            page.screenshot(path=str(output / "dashboard-map-polyglot.png"))
            checks["multi_language_functions_sections_badges_and_map"] = True

            # ---- Simulate outage/change: cascading chain, risk score, map overlay, deep link ----
            page.goto(f"{base}/#repo={sample}&view=graph&node=res%3Aredis", wait_until="networkidle")
            expect(page.locator("#graph-panel h3")).to_have_text("Redis")
            expect(page.locator("#graph-panel .sim-control button")).to_have_text("Analyze impact")
            with page.expect_response("**/simulate") as response:
                page.locator("#graph-panel .sim-control button").click()
            simulation = response.value.json()
            assert response.value.status == 200 and simulation["risk"]["level"] in {"low", "medium", "high"}
            assert any(item["qualname"] == "authenticate_user" and item["errors"] for item in simulation["affected"])
            expect(page.locator(".impact-box .impact-level")).to_have_text(simulation["risk"]["level"])
            expect(page.locator(".impact-box .confidence-level")).to_have_text(simulation["risk"]["confidence"]["level"])
            expect(page.locator("#graph-panel")).not_to_contain_text("/100")
            expect(page.locator(".blind-spots")).to_contain_text("can't see")
            expect(page.locator("#graph-panel .sim-chain").first).to_be_visible()
            expect(page.locator(".graph-node.sim-target")).to_have_count(1)
            expect(page.locator(".graph-node.sim-hit")).to_have_count(len(simulation["affected"]) + len(simulation["references"]))
            assert "simulate=res%3Aredis" in page.evaluate("location.hash")
            page.screenshot(path=str(output / "dashboard-simulate.png"))
            page.locator("#graph-panel .graph-panel-head .sim-control select").select_option("latency")
            expect(page.locator("#graph-panel h3")).to_contain_text("is slow")
            restored = context.new_page()
            restored.goto(page.url, wait_until="networkidle")
            expect(restored.locator(".impact-box")).to_be_visible()
            expect(restored.locator("#graph-panel h3")).to_contain_text("Redis is slow")
            restored.close()
            page.locator("#graph-panel .graph-panel-head button", has_text="Close").click()
            expect(page.locator(".graph-node.sim-hit")).to_have_count(0)
            checks["impact_analysis_chain_confidence_blind_spots_overlay_and_link"] = True

            # ---- Shareable search link re-runs the search ----
            page.goto(f"{base}/#repo={sample}&q=Which+functions+connect+to+Redis+cache%3F", wait_until="networkidle")
            expect(page.locator("#results-area")).to_be_visible()
            expect(page.locator("#question")).to_have_value("Which functions connect to Redis cache?")
            checks["shared_search_link_reruns_search"] = True

            page.set_viewport_size({"width": 390, "height": 844})
            page.goto(base, wait_until="networkidle")
            expect(page.locator("#db-status")).to_have_text("Ready")
            page.select_option("#repository-select", sample)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            checks["mobile_390px_no_horizontal_overflow"] = True
            page.fill("#question", "What does authenticate_user do?")
            with page.expect_response("**/api/ask") as response:
                page.locator("#ask-button").click()
            assert response.value.json()["route"]["perspective"] == "behavior"
            expect(page.locator("#inspector-body .code-lines")).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            checks["mobile_search_and_stacked_inspector"] = True
            page.screenshot(path=str(output / "dashboard-mobile.png"))
            assert not errors, errors
            assert not external, external
            checks["no_browser_errors_or_third_party_frontend_requests"] = True
            report = {"passed": True, "verified_at": datetime.now(UTC).isoformat(), "checks": checks, "browser": browser.version,
                      "provider": "offline", "errors": errors, "external_requests": external}
            (output / "browser-verification.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(report, indent=2))
        finally:
            browser.close()
            for name in created:
                cleanup_repository(name, settings)


if __name__ == "__main__":
    main()
