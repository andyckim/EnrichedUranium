from flask import Flask, request, jsonify
from flask_cors import CORS
from preprocess import process_payload
from report import create_jira_ticket

app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": "*", "methods": ["POST", "OPTIONS"], "allow_headers": ["Content-Type"]}})


@app.route("/api/explain", methods=["POST", "OPTIONS"])
def explain():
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
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(port=5001, debug=True)
