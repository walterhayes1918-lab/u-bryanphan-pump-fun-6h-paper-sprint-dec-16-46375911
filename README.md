# Pump.fun 6H Paper Sprint Bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/walterhayes1918-lab/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/walterhayes1918-lab/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

A deterministic Python paper-trading bot for the 6-hour Pump.fun replay
sprint. It selectively follows strong net-buy flow with small probe entries,
adds to winners while flow stays positive, exits mechanically on stops,
flow reversal and time limits, keeps drawdown brakes and the round-trip
guardrail pace in view, and answers every batch with orders on stdout.
Run it with `python3 main.py` under the make.fun pumpfun-replay harness.
