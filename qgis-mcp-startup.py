"""Executed by QGIS Desktop on its own Qt thread (including the real iface)."""

import qgis.utils
from qgis_mcp_plugin.server import QgisMCPServer

# Keep a module-global reference for the lifetime of QGIS.
qgis_mcp_server = QgisMCPServer(host="127.0.0.1", port=9876, iface=qgis.utils.iface)
if not qgis_mcp_server.start():
    raise RuntimeError(f"QGIS MCP plugin failed: {qgis_mcp_server.start_error}")
