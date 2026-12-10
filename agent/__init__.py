"""AI risk agent layer (Hafta 7; FR-7, NFR-8, NFR-9; SYSTEM_DESIGN §2.2 `agent-runner`).

Modules:

* :mod:`agent.llm`      — provider-neutral LLM interface (``LLMClient``), the Anthropic
  implementation, a scripted fake for tests, and the reusable tool-loop /
  ``complete_structured`` helper shared by the breach note, board report and scenario
  suggestion features.
* :mod:`agent.tools`    — the ONLY tools the LLM may call: four read-only api endpoints.
* :mod:`agent.verify`   — number verification (every number in a note must come from a
  tool output of the same run).
* :mod:`agent.prompts`  — Turkish system prompts and JSON schemas.
* :mod:`agent.runner`   — the ``agent-runner`` process loop (consumes ``breaches`` under
  ``cg:agent``, saves notes through ``POST /internal/notes``).

Importing this package is cheap: the Anthropic SDK is imported lazily, so the api can
import ``agent.news`` without pulling the SDK in. agent-runner has NO database connection.
"""
