"""Explicit task-route validation and route-specific guidance."""

from .errors import RouterError

ROUTES = ("inspect", "design", "motion", "calculate", "research", "review")

ROUTE_GUIDANCE = {
    "inspect": "Inspect the supplied files or system. Report observations and evidence; do not make changes.",
    "design": "Develop a practical design proposal. State assumptions, interfaces, fabrication constraints, and unresolved decisions.",
    "motion": "Analyze or plan motion and animation. State coordinate systems, timing, constraints, and validation steps.",
    "calculate": "Show equations, units, assumptions, inputs, and intermediate results. Flag sensitivity and uncertainty.",
    "research": "Research the question and distinguish sourced facts from assumptions. Include source links when available.",
    "review": "Review the supplied design or work against explicit criteria. Rank findings by severity and give evidence and corrective actions.",
}


def validate_route(route: str) -> str:
    normalized = route.strip().lower()
    if normalized not in ROUTES:
        allowed = ", ".join(ROUTES)
        raise RouterError(f"Unknown route {route!r}. Choose one of: {allowed}.")
    return normalized
