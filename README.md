# ALEO Wallet Tracker

A static, mobile-friendly Wallet Value chart (pure HTML/CSS/JS, no build step) for GitHub Pages.
For tracking & entertainment only, not financial advice.

- `index.html` loads `data.json` and draws the chart (1W / 1M / 3M / ALL, dashed Est. cost (FIFO) line, touch + mouse scrubbing).
- `update_site.py` refreshes `data.json` from live Coinbase candles, the on-chain ZKWorkPool stake and the BetaStaking APR.
  `python3 update_site.py` regenerates only; `python3 update_site.py --push` also commits + pushes to the git remote.
- `history.json` is the balance + FIFO-cost history the updater extends each run. `seed_history.py` was the one-time seed.

## Publish on GitHub Pages
1. Create a GitHub repo, then: `git remote add origin <repo-url> && git push -u origin main`
2. Repo Settings -> Pages -> Deploy from branch -> `main` / root. The link is `https://<user>.github.io/<repo>/`.
3. Run `python3 update_site.py --push` nightly (cron or the existing 7:30 PM CT routine).

## Privacy
The wallet address is never stored in this repo; the updater reads it at run time from `ALEO_WALLET_ADDRESS`,
`~/.aleo-live-chart/wallet`, or the box-local tracker config, and a guard blocks any file containing an `aleo1...` address.
The page does publish the ALEO balance, value and cost figures, and carries a `noindex` tag (not a password).
