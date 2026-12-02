# nhl-playoff-picture-data

Data feed for the **NHL Playoff Picture** app on the Glance Developer Network.

- `model/build_feed.py` simulates the rest of the regular season 10,000 times for playoff, division-title and No. 1 seed odds. Each game and each team uses its own fixed random numbers, so one result doesn't reshuffle unrelated odds. A game in progress uses a live chance from its score and the time left.
- `model/nhl-playoff-web` is the exact clinch/elimination engine (points, regulation wins, tiebreakers) that finds tonight's scenarios. They're worked out from the morning's standings and checked off as games finish.
- Each run builds only when a game is live or has just changed state, plus once each morning.

Feed (latest only, `feed` branch):
https://raw.githubusercontent.com/cdav23/nhl-playoff-picture-data/feed/feed.json

Data: the NHL's public API (api-web.nhle.com). Odds are in-house estimates, not official.
