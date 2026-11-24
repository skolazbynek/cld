"""The broker's action registry, built from the five action modules' ACTION tuples.

Nothing outside this list is dispatchable: there is no discovery, and core looks up only here.
"""

from ..contract import Action
from . import graphql, jobs, listing, run_tests, task_agent

_MODULES = (run_tests, listing, task_agent, jobs, graphql)

REGISTRY: dict[str, Action] = {
    action.name: action for module in _MODULES for action in module.ACTION
}
