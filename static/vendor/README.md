# Vendored frontend libraries

Third-party JS/CSS served from our own origin instead of a CDN, so a change
upstream (a new commit, a compromised maintainer account, a moved branch) can
never alter what runs on steepseeker.com. Each folder holds the library's
unmodified published file(s) plus its `LICENSE`, except heightgraph, which is
hand-patched (see its own README).

| Folder | Version / source | License |
| --- | --- | --- |
| `leaflet.geometryutil/` | [makinacorpus/Leaflet.GeometryUtil](https://github.com/makinacorpus/Leaflet.GeometryUtil) `src/leaflet.geometryutil.js` at commit `0e33420f6edda2300cf1650d92d3acc4dda555e3` | BSD-3-Clause |
| `leaflet.almostover/` | [makinacorpus/Leaflet.AlmostOver](https://github.com/makinacorpus/Leaflet.AlmostOver) `src/leaflet.almostover.js` at commit `b1bd8ed982b3e9bf3ecd07888a2bc5449bc4bdb0` | MIT |
| `leaflet.locatecontrol/` | npm `leaflet.locatecontrol@0.91.0`, `dist/` | MIT |
| `leaflet-rotate/` | npm `leaflet-rotate@0.2.8`, `dist/leaflet-rotate-src.js` | GPL-3.0 |
| `panzoom/` | npm `@panzoom/panzoom@4.5.1`, `dist/panzoom.min.js` | MIT |
| `leaflet.heightgraph/` | npm `leaflet.heightgraph@1.4.0`, patched for feet | MIT |

Leaflet itself still loads from unpkg, pinned to 1.9.4 with an SRI
`integrity` hash, so the browser rejects any altered copy.

To upgrade one: download the new version's file(s) from the source above,
read through the diff, replace the file in place, and update this table.
Templates link these through `asset_url(...)`, so the URL changes with the
file's contents and browsers/the service worker pick up the new copy.
