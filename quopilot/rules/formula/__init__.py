"""Salesforce validation rule formula engine.

Public API mirrors the pre-split flat module (`quopilot.rules.formula`) so
existing imports keep working unchanged. Layout of the package:

    tokenizer.py   — lexer, Token, GLOBAL_REF support
    ast.py         — AST node classes + extract_*/flatten_* walkers
    parser.py      — precedence-climbing Parser, parse_formula
    evaluator.py   — _TEXT_TYPES, 3VL helpers, evaluate
    describer.py   — describe_formula, describe_rule, _fix_for_condition
    llm.py         — Haiku fallback + L1 cache + describe_triggered_branches
    github.py      — fetch_validation_rules + Tooling-API equivalent
    branches.py    — get_validation_error_details / get_at_risk_details

Usage:
    python -m quopilot.rules.formula <record_json_file> <github_repo_url>

A sample record_json_file lives at examples/record.json.
"""

# Re-exports use the `name as name` alias form so ruff sees them as explicit
# public re-exports (PEP 8 § "Public and Internal Interfaces").

from .ast import BinOp as BinOp
from .ast import FieldRef as FieldRef
from .ast import FuncCall as FuncCall
from .ast import GlobalRef as GlobalRef
from .ast import Literal as Literal
from .ast import UnaryOp as UnaryOp
from .ast import extract_fields as extract_fields
from .ast import extract_global_refs as extract_global_refs
from .ast import extract_prior_value_fields as extract_prior_value_fields
from .ast import flatten_and as flatten_and
from .ast import flatten_or as flatten_or
from .branches import _extract_field_ref as _extract_field_ref
from .branches import explain_validation_errors as explain_validation_errors
from .branches import get_at_risk_details as get_at_risk_details
from .branches import get_validation_error_details as get_validation_error_details
from .describer import _fix_for_condition as _fix_for_condition
from .describer import _humanize_field as _humanize_field
from .describer import describe_formula as describe_formula
from .describer import describe_rule as describe_rule
from .evaluator import _TEXT_TYPES as _TEXT_TYPES
from .evaluator import _to_num as _to_num
from .evaluator import _try_to_num as _try_to_num
from .evaluator import _values_equivalent as _values_equivalent
from .evaluator import evaluate as evaluate
from .github import fetch_validation_rules as fetch_validation_rules
from .github import fetch_validation_rules_tooling as fetch_validation_rules_tooling
from .github import parse_github_url as parse_github_url
from .llm import _LLM_CACHE_MAX as _LLM_CACHE_MAX
from .llm import _is_adequate as _is_adequate
from .llm import _llm_cache as _llm_cache
from .llm import _llm_explain_branch as _llm_explain_branch
from .llm import describe_triggered_branches as describe_triggered_branches
from .parser import Parser as Parser
from .parser import parse_formula as parse_formula
from .tokenizer import Token as Token
from .tokenizer import _unescape_string as _unescape_string
from .tokenizer import tokenize as tokenize
