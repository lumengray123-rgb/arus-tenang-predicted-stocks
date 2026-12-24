# arus-tenang-predicted-stocks

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/lumengray123-rgb/arus-tenang-predicted-stocks/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/lumengray123-rgb/arus-tenang-predicted-stocks/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

Arus Tenang Equities: a calm, diversified long basket of liquid US large
caps and index ETFs paper-trading live on predicted.gg across the NYSE
sessions of predicted-stocks-week-01, sized for MPPM(gamma=10) with a
drawdown brake, winner trims, and a final-session profit lock. Every
race order is tagged mf1.<commit8>.<n>; the sandbox entrypoint only
copies the bind receipt PREDICTED.json to /output.

## Run it

```sh
python3 bind.py   # once: writes PREDICTED.json (needs the env vars in bind.py)
RACE_COMMIT8=<submitted-commit8> python3 bot.py
```
