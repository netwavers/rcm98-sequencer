"""RCM98-style TUI MIDI sequencer (Phase 1-8).

Layers:
  model             -- Song/Track/Measure/Event model, edit/transform/undo API,
                       structure/absolute-tick expansion
  format_rcp        -- RCP/R36/G36 parser (+ CM6/GSD control files)
  format_rcp_export -- RCP/R36/G36 binary exporter
  format_smf        -- Standard MIDI File import (via mido)
  format_smf_export -- Standard MIDI File Format 1 exporter
  rhythm / lane     -- drum rhythm matrix & controller lane models
  mt32gm / instnames-- MT-32/GS -> GM playback translation & instrument names
  player            -- playback engine (live mute/solo, loop, click, ports)
  app               -- curses TUI
"""

__version__ = "0.8.0"
