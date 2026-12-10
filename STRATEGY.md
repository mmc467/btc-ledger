# Strategy

Score is final BTC × (1 − worst drawdown) over 288 fifteen-minute candles,
with a 0.3% fee per trade and a 20%-of-holdings minimum clip. Fees and
drawdown are punished more than missed upside, so the bot is defensive:

- **Warmup:** no trend entries for the first 36 candles per asset (9 hours)
  while the EMAs settle.
- **Entry (all must hold):** fast EMA (12) above slow EMA (36), price above
  the slow EMA, +2.0% or more versus BTC over the last 4 hours, still rising
  over the last hour, and no volatility spike (16-candle log-return stdev
  ≤ 1.2%). Buys are minimum 20% clips; total alt exposure is capped at 60%
  of holdings, so at least 40% always stays in BTC.
- **Exit:** hard stop at −1.2% from entry; trailing stop 1.8% below the
  peak since entry, tightening to 1.2% once the position is up 3%. Exits
  sell the whole position. After an exit the asset cools down for 32
  candles (8 hours) to avoid whipsaw re-entries.
- **Trade cap:** at most 8 entry orders in the whole window — at 0.3% a
  side, churn is the surest way to bleed BTC.
- **End of window:** positions are closed on the second-to-last step so
  the exit fills; an order on the last step would not fill.
- **Minimum bar:** an entry needs at least one filled trade. If no trend
  ever qualified by step 240, the bot takes one minimal 20% ETH position,
  still governed by the same stop rules.

The bot is deterministic (no randomness), uses only the standard library,
keeps no network access, and answers every candle line with exactly one
decision line, flushed immediately.
