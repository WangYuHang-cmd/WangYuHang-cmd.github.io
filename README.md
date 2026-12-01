# wangyuhang-cmd.github.io

Personal academic website of **Yuhang Wang** (University of South Florida, MOTIF-Lab) — https://wangyuhang-cmd.github.io

- `index.html` — home page (standalone HTML; assets in `assets/dark/`)
- `*.md` + `_layouts/dark.html` — Projects, Publications, Awards, Blogs, Teams, Hobbies
- `<project>/index.html` — nine project pages (`openlka`, `adasto`, `baton`, `drivedna`, `drivemotion`, `vlalert`, `tridrive`, `cantraj`, `vtt`) sharing `assets/proj/` and `projectpage-lib/`
- `tools/projpipe/` — maintenance scripts for the project pages (not published). Before committing page data run
  `python3 -B tools/projpipe/validate.py --page <name>`; for OpenLKA first run `tools/projpipe/openlka_privacy.py apply`.
- Analytics: set your Google Analytics 4 ID in `assets/dark/analytics.js` (empty = none).

Site design and content © Yuhang Wang. The original Jekyll scaffolding came from an MIT-licensed template (see `LICENSE`).
