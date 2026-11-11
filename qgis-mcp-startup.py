"""Executed by QGIS Desktop on its own Qt thread (including the real iface)."""

import qgis.utils
from qgis_mcp_plugin.server import QgisMCPServer

# Keep a module-global reference for the lifetime of QGIS.
qgis_mcp_server = QgisMCPServer(host="127.0.0.1", port=9876, iface=qgis.utils.iface)
if not qgis_mcp_server.start():
    raise RuntimeError(f"QGIS MCP plugin failed: {qgis_mcp_server.start_error}")

# Only enable the explicitly installed desktop basemap plugin alongside MCP.
qgis.utils.updateAvailablePlugins()
if not qgis.utils.loadPlugin("quick_map_services") or not qgis.utils.startPlugin("quick_map_services"):
    raise RuntimeError("QuickMapServices could not be activated")
from qgis.core import QgsMessageLog
QgsMessageLog.logMessage("QuickMapServices started", "PV-D-A-CH")
print("PV-D-A-CH QuickMapServices started", flush=True)
