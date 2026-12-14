"""DDSRem EmbyReverseProxy 3.0.0 core, GPL-3.0.
Upstream: https://github.com/DDSRem-Dev/MoviePilot-Plugins/tree/main/plugins.v3/embyreverseproxy
Original proxy_app.py blob: 460a04fe6259b788adb07da61b26f8cb1406c0aa
Original external_players.py blob: 68e67b295db2d2ebab53bb6a3733b8f7ec9aadad
CloudSubscribe uses the vendored DDSRem routes, UI/player adapters, and a
single playback pipeline with its signed-source authorization boundary.
Local adaptations restrict CDN headers/redirects, scope caches, and sign
external-player launch links; the original unrestricted flow is not exposed.
See LICENSE for upstream terms.
"""
