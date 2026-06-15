"""System/infra endpoints. Today: Prometheus scrape only."""

from flask import Blueprint, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

bp = Blueprint("system", __name__)


@bp.route("/metrics")
def metrics():
    """Prometheus metrics scrape endpoint."""
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)
