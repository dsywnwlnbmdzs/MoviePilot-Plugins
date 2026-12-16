# Independent cloud routing (1.7.17)

Each drive has a new opt-in 独立网盘分类 group in its existing configuration. Set the media-library root to the common cloud parent, then specify relative paths (defaults: 电影, 电视剧, 动漫, 未识别). Animated television is detected from genre 16 or known animation classifications; animated feature films remain movies. Subcategories are optional and disabled by default. Legacy settings retain their existing paths until the new mode is enabled.

Reuse checks only the selected cloud account and category. It prefers the canonical folder, then a unique same-title/year or explicit TMDB identity, and recognizes common season-folder names. An unchecked directory read or ambiguous match stops planning; no existing file or folder is migrated or deleted. A differently named directory without a safe identity match may still require manual reconciliation. Paths are relative and disjoint. STRM uses the resulting cloud-relative path. The inbox passes its actual drive and reader instead of inheriting the active drive's routing.

Tests: python -m unittest discover -s tests -p test_cloud_routing.py. Full host integration and real cloud transfer still need deployment verification.
