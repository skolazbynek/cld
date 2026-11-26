"""The broker's action registry, built from the action modules' ACTION tuples.

Nothing outside this list is dispatchable: there is no discovery, and core looks up only here.
"""

from ..contract import Action
from . import config, graphql, jobs, listing, run_tests, task_agent

_MODULES = (run_tests, listing, task_agent, jobs, graphql, config)

REGISTRY: dict[str, Action] = {
    action.name: action for module in _MODULES for action in module.ACTION
}
