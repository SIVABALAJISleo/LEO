import ast
import logging
import operator
import re
from typing import Dict, Tuple

logger = logging.getLogger(__name__)

_ALLOWED_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_ALLOWED_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _safe_eval_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _safe_eval_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_BIN_OPS:
        left = _safe_eval_node(node.left)
        right = _safe_eval_node(node.right)
        return _ALLOWED_BIN_OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _ALLOWED_UNARY_OPS:
        return _ALLOWED_UNARY_OPS[type(node.op)](_safe_eval_node(node.operand))
    raise ValueError("Disallowed expression node")


class AdaptiveModelRouter:
    """
    Subsystem 8: Adaptive Model Router.
    Inference Avoidance Mechanism. Routes queries to the cheapest possible solver.
    Hierarchy: Rule Engine -> Calculator -> Search -> Tiny Model -> Medium Model -> Large Model.
    """
    def __init__(self):
        self.rules: Dict[str, str] = {
            "hello": "Hello! I am LEO AI V∞ Research Edition. How can I assist you?",
            "who are you": "I am LEO, a highly optimized artificial intelligence.",
            "what is your version": "V∞ Intelligence Resonance Architecture (IRA).",
        }

    def _check_calculator(self, query: str) -> Tuple[bool, str]:
        """Detects if a query is purely arithmetic and evaluates it via a strict AST walker (no eval)."""
        if len(query) <= 128 and re.match(r"^[\d\+\-\*\/\(\)\.\s]+$", query) and any(char.isdigit() for char in query):
            try:
                tree = ast.parse(query, mode="eval")
                result = _safe_eval_node(tree)
                if float(result).is_integer():
                    return True, str(int(result))
                return True, str(result)
            except Exception:
                pass
        return False, ""

    def _check_rules(self, query: str) -> Tuple[bool, str]:
        """Checks if a query matches a hardcoded, zero-compute heuristic rule."""
        q = query.lower().strip()
        if q in self.rules:
            return True, self.rules[q]
        for key, val in self.rules.items():
            if key in q and len(q) < 50:
                return True, val
        return False, ""

    def route_query(self, query: str) -> str:
        """
        Determines the optimal execution path for the given prompt.
        Returns the routing destination string (e.g., 'RULE_ENGINE', 'CALCULATOR', 'LARGE_MODEL').
        """
        is_rule, _ = self._check_rules(query)
        if is_rule:
            logger.info("Routing query to RULE_ENGINE (Zero-Compute).")
            return "RULE_ENGINE"

        is_math, _ = self._check_calculator(query)
        if is_math:
            logger.info("Routing query to CALCULATOR (Zero-Compute).")
            return "CALCULATOR"

        search_keywords = ["search", "find", "where", "lookup", "definition"]
        if any(w in query.lower() for w in search_keywords) and len(query.split()) < 15:
            logger.info("Routing query to RETRIEVAL_ENGINE (Low-Compute).")
            return "RETRIEVAL_ENGINE"

        if len(query.split()) < 20:
            logger.info("Routing query to TINY_MODEL (Medium-Compute).")
            return "TINY_MODEL"

        logger.info("Routing query to LARGE_MODEL (High-Compute - Unavoidable).")
        return "LARGE_MODEL"
