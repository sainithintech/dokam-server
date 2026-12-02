# DoKam payments server (Razorpay)

Small stateless FastAPI service for the direct-download DoKam app. It keeps the
Razorpay **secret key** off the phone, creates ₹49 orders, verifies payments,
restores purchases, and publishes the policy pages.

| Endpoint | What it does |
|---|---|
| `POST /pro/order` | Creates a ₹49 Razorpay order; returns order ID and the public key ID |
| `POST /pro/verify` | Checks Razorpay's signature and the payment, returns `{"pro": true}` |
| `POST /pro/restore` | Restores Pro from a Razorpay payment ID (`pay_…`) |
| `GET /legal/` | Terms, Privacy, Data & Security, Refund, Delivery, Contact, Help |
| `GET /health` | Health check |

## Run the tests
```
pip install -r requirements.txt
python build_legal_site.py
pytest -q
```

## Settings (environment variables)
| Name | Value |
|---|---|
| `RAZORPAY_KEY_ID` | Razorpay Dashboard → Account & Settings → API Keys (start with **test** keys) |
| `RAZORPAY_KEY_SECRET` | Same place. **Never put this in the app or in git.** |
| `OPENROUTER_API_KEY` | openrouter.ai → Keys. For AI pose ideas (`POST /pose/ideas`): free open vision models first (Nemotron, Gemma 4). Set a $0 credit limit to stay free. `POSE_PAID_FALLBACK=1` adds a cheap paid model when all free ones are busy. |
| `PRICE_PAISE` | `4900` (default, ₹49 incl. GST) |
| `ADMIN_PASSWORD` | Admin panel password: long and random (at least 10 characters; the panel stays off without it) |
| `DATA_DIR` | Folder for `dokam.db` (price, codes, payments). Must be a **persistent disk**: `/data` in Docker |

## What this server serves

| Path | What |
|---|---|
| `/` | Website: features, Free vs Pro (live price), store buttons (links at the bottom of `static/site/index.html`) |
| `/admin` | Admin panel: price, promo codes, access codes, payments, live activity |
| `/legal/…` | Terms, privacy, refund and other policy pages |
| `/pro/…` | The app's payment API |

Promo codes lower the price (% or ₹ off, with an optional use limit and
expiry). Access codes unlock Pro for free (gifts, creators, store reviewers).
Both work in the app under Pro → "Have a code?". A price change applies at
once: the app reads it each time Pro is opened.

## Deploy (any one)
- **Render** (free tier): New → Web Service → this repo, root directory `apps/dokam/server`,
  build `pip install -r requirements.txt`, start `uvicorn main:app --host 0.0.0.0 --port $PORT`,
  add the two Razorpay variables.
- **Google Cloud Run:** `gcloud run deploy dokam-pay --source . --region asia-south1 --allow-unauthenticated`,
  then set the variables.

Then build the app pointing at it:
```
flutter build apk --release --split-per-abi --obfuscate --split-debug-info=build/debug-info \
  --dart-define=DOKAM_API=https://YOUR-SERVER
```
Without `DOKAM_API` the app shows "payments not available".

## Razorpay activation
Razorpay reviews your website before enabling live payments. Give them these URLs:
`/legal/terms.html`, `/legal/privacy.html`, `/legal/refund.html`, `/legal/delivery.html`, `/legal/contact.html`.

## Refunds
Refund in the Razorpay Dashboard. A refunded payment no longer restores Pro.
