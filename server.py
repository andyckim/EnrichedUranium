from flask import Flask, request, jsonify, redirect
from flask_cors import CORS
from preprocess import process_payload
from report import create_jira_ticket, get_user_escalations
from auth import create_authorize_url, exchange_code, upsert_user

app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": "*", "methods": ["GET", "POST", "OPTIONS"], "allow_headers": ["Content-Type", "Authorization", "X-Salesforce-Id"]}})


@app.route("/api/explain", methods=["POST", "OPTIONS"])
def explain():
    """Accept a validation-error payload from the extension and return explanations."""
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json()
    # print(payload)
    if not payload:
        return jsonify({"error": "Missing JSON payload"}), 400

    try:
        result = process_payload(payload)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/report-error", methods=["POST", "OPTIONS"])
def report_error():
    """Create a Jira ticket for an escalated validation error."""
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json()
    if not payload:
        return jsonify({"error": "Missing JSON payload"}), 400

    try:
        result = create_jira_ticket(
            record_id=payload.get("recordId"),
            rule=payload.get("rule"),
            all_fields=payload.get("allFields", []),
            salesforce_id=payload.get("salesforce_id"),
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/escalations", methods=["GET", "OPTIONS"])
def escalations():
    """Return all escalated tickets for a user, with current Jira statuses."""
    if request.method == "OPTIONS":
        return "", 204

    sf_id = request.args.get("salesforce_id")
    if not sf_id:
        return jsonify({"error": "Missing salesforce_id"}), 400

    try:
        result = get_user_escalations(sf_id)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/auth/login", methods=["GET"])
def auth_login():
    """Redirect the user to the Salesforce OAuth authorization page."""
    url, _ = create_authorize_url()
    return redirect(url)


@app.route("/api/auth/callback", methods=["GET"])
def auth_callback():
    """Handle the OAuth callback: exchange code for tokens, upsert user, notify popup."""
    code = request.args.get("code")
    state = request.args.get("state")
    if not code:
        return jsonify({"error": "Missing authorization code"}), 400

    try:
        result = exchange_code(code, state)
        user = upsert_user(result["user"])

        return f"""
        <html><body><script>
            window.opener?.postMessage({{
                type: "sfx-login",
                user: {{
                    salesforce_id: "{user['salesforce_id']}",
                    display_name: "{user.get('display_name', '')}",
                    email: "{user.get('email', '')}"
                }}
            }}, "*");
            window.close();
        </script><p>Logged in. You can close this window.</p></body></html>
        """
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/auth/me", methods=["GET", "OPTIONS"])
def auth_me():
    """Return the current user's profile from MongoDB using the X-Salesforce-Id header."""
    if request.method == "OPTIONS":
        return "", 204

    sf_id = request.headers.get("X-Salesforce-Id")
    if not sf_id:
        return jsonify({"error": "Not authenticated"}), 401

    from db import get_users
    user = get_users().find_one({"salesforce_id": sf_id}, {"_id": 0})
    if not user:
        return jsonify({"error": "User not found"}), 404

    user["created_at"] = user["created_at"].isoformat()
    user["last_login"] = user["last_login"].isoformat()
    return jsonify(user)


if __name__ == "__main__":
    app.run(port=5001, debug=True)
