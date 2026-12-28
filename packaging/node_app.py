"""The JARVIS fleet node app's entry point: the window (fleet/jarvis_node_gui.py) with the agent bundled
beside it. Built by packaging/build_node_app.py."""
import sys

import jarvis_node
import jarvis_node_cli
import jarvis_node_gui
import studio_models

_ = jarvis_node, jarvis_node_cli, studio_models  # imported so PyInstaller bundles what it imports; the window loads the file from the bundle

sys.exit(jarvis_node_gui.main())
