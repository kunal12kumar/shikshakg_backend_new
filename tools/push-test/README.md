# Push test page

A throwaway page to get a real browser push token and prove delivery. Not part of the product.

    python -m http.server 5500 --bind 127.0.0.1   # run inside this folder

Open http://localhost:5500/index.html in Chrome, allow notifications, copy the token, then:

    python -m uv run python -m scripts.check_fcm path/to/service-account.json <TOKEN>

The Firebase web config in the files is public by design. The service-account key is NOT in the repo and must never be.
