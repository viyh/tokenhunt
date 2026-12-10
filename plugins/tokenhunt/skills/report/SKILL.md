---
name: report
description: Find what eats your Claude Code tokens. Analyzes this machine's transcripts and opens an interactive report in the browser.
disable-model-invocation: true
allowed-tools: Bash(bash "${CLAUDE_PLUGIN_ROOT}/scripts/tokenhunt.sh" *)
---

!`bash "${CLAUDE_PLUGIN_ROOT}/scripts/tokenhunt.sh" --out-dir "${CLAUDE_PLUGIN_DATA}" --open`

The tokenhunt report above was rebuilt from local transcripts and opened in the browser. Reply in at most four short lines: the report path, the 30-day cost at API list prices, and the top cost items from the summary. Do not run tools or read files.
