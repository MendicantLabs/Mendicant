"""Tool subsystem.

Submodules are imported directly by callers (e.g. ``from mendicant.tools.runtime
import RealToolRuntime``); this package intentionally re-exports nothing. The
former ``AgentToolHost``/``ToolHostError`` host (``agent_host.py``) and its
``custom_mcp.py`` adapter were dead code with no consumers and were removed
under H-06 to shrink the audit surface.
"""