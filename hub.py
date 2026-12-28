import html
import json
import textwrap
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from allocator import check_affordability

DEFAULT_HUB_HOST = "127.0.0.1"
DEFAULT_HUB_PORT = 4400

def build_hub_html(current_categories, income_gap):
    option_lines = []
    for category in current_categories:
        group_name = category["category_group"]
        category_name = category["category_name"]
        escaped_group = html.escape(group_name, quote=True)
        escaped_name = html.escape(category_name, quote=True)
        option_lines.append(
            f'<option data-group="{escaped_group}" data-name="{escaped_name}">'
            f"{escaped_name}"
            f"</option>"
        )
    options_html = "".join(option_lines)
    income_gap_text = f"${income_gap:+,.2f}/mo"

    return textwrap.dedent(f"""\
        <!DOCTYPE html>
        <html lang="en">
        <head>
          <meta charset="utf-8">
          <title>YNAB Affordability Hub</title>
          <style>
            body {{ max-width: 640px; margin: 40px auto; padding: 0 16px; text-align: center; font-family: system-ui, sans-serif; }}
            h1 {{ font-size: 1.4rem; }}
            pre {{ text-align: left; white-space: pre-wrap; }}
          </style>
        </head>
        <body>
          <h1>Purchase Affordability Check</h1>
          <p>Income gap: {income_gap_text} (restart to refresh)</p>
          <form id="check-form">
            <select id="category-select" required>{options_html}</select>
            <input id="amount-input" type="number" step="0.01" min="0.01" placeholder="Amount" required>
            <button type="submit">Check</button>
            <button type="button" id="stop-button">Stop Hub</button>
          </form>
          <pre id="result"></pre>
          <script>
            const resultBox = document.getElementById("result");
            document.getElementById("check-form").addEventListener("submit", async (event) => {{
              event.preventDefault();
              const select = document.getElementById("category-select");
              const selected = select.options[select.selectedIndex];
              const params = new URLSearchParams({{
                group: selected.dataset.group,
                category: selected.dataset.name,
                amount: document.getElementById("amount-input").value,
              }});
              const response = await fetch("/check?" + params.toString());
              const data = await response.json();
              if (!response.ok) {{
                resultBox.textContent = data.error;
                return;
              }}
              const lines = [
                `${{data.category_group}} / ${{data.category_name}} — $${{data.amount.toFixed(2)}} -> ${{data.can_afford ? "YES" : "NO"}}`,
                `Balance: $${{data.balance.toFixed(2)}} -> $${{data.category_remaining_after.toFixed(2)}} (2m normal: $${{data.normal_remaining_2m.toFixed(2)}}, 3m limit: $${{data.limit_3m.toFixed(2)}})`,
                `Income gap: ${{data.income_gap.toFixed(2)}}/mo`,
                ...data.reasons.map((reason) => `Reason: ${{reason}}`),
              ];
              if (!data.can_afford) {{
                lines.push(data.months_needed !== null
                  ? `Suggested savings goal: $${{data.target_amount.toFixed(2)}} (save $${{data.monthly_available.toFixed(2)}}/mo -> ${{data.months_needed}} month(s), target ${{data.target_date}})`
                  : `Suggested savings goal: $${{data.target_amount.toFixed(2)}} (no target date until income exceeds projected spend)`);
              }}
              resultBox.textContent = lines.join("\\n");
            }});
            document.getElementById("stop-button").addEventListener("click", async () => {{
              await fetch("/shutdown", {{ method: "POST" }});
              resultBox.textContent = "Hub stopped. You can close this tab.";
              for (const button of document.querySelectorAll("button")) {{
                button.disabled = true;
              }}
            }});
          </script>
        </body>
        </html>
    """)

def make_hub_handler(current_categories, limit_by_key, income_gap, spending_goal_categories):
    hub_categories = [
        category
        for category in current_categories
        if category["category_name"] in spending_goal_categories
    ]
    categories_by_key = {
        (category["category_group"], category["category_name"]): category
        for category in hub_categories
    }
    page_bytes = build_hub_html(hub_categories, income_gap).encode("utf-8")

    class HubHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page_bytes)))
                self.end_headers()
                self.wfile.write(page_bytes)
                return

            if parsed.path == "/check":
                query = parse_qs(parsed.query)
                group_name = query.get("group", [""])[0]
                category_name = query.get("category", [""])[0]
                amount_text = query.get("amount", [""])[0]

                try:
                    amount = float(amount_text)
                except ValueError:
                    self._send_json(400, {"error": f"Invalid amount: {amount_text}"})
                    return

                if amount <= 0:
                    self._send_json(400, {"error": "Amount must be greater than 0."})
                    return

                match = categories_by_key.get((group_name, category_name))
                if match is None:
                    self._send_json(404, {"error": f"Category not found: {group_name} / {category_name}"})
                    return

                limit_3m = limit_by_key.get((match["category_group"], match["category_name"]), 0.0)
                result = check_affordability(match, limit_3m, amount, income_gap)
                self._send_json(200, result)
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self):
            if urlparse(self.path).path == "/shutdown":
                self._send_json(200, {"status": "stopping"})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            self._send_json(404, {"error": "Not found"})

    return HubHandler

def run_hub(current_categories, limit_by_key, income_gap, spending_goal_categories):
    handler = make_hub_handler(current_categories, limit_by_key, income_gap, spending_goal_categories)
    url = f"http://{DEFAULT_HUB_HOST}:{DEFAULT_HUB_PORT}"
    server = ThreadingHTTPServer((DEFAULT_HUB_HOST, DEFAULT_HUB_PORT), handler)
    server.daemon_threads = True
    print(f"\nHub running at {url} (Use Stop Hub button or Ctrl+C)")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()
    print("\nHub stopped.")