# Session 1 homework · lewisodonnell

## P01
Agent and version (`claude --version` or `codex --version`): Claude Code, `2.1.335 (Claude Code)`
- Checker verdict (the first line and the summary): PASS at the known optimum; `solution.json` has status `optimal`, and the contract suite passes (12 passed).

  ```text
  PASS
    recomputed objective = 835.520000
      cancellation penalties = 0.000000
      energy and degradation = 625.520000
      deadhead = 210.000000
    reported objective = 835.520000
    known optimum = 835.520000
    gap to known optimum = -0.000000 (-0.0000%)
  ```

  The minus sign on the gap is floating-point rounding; the recomputed cost differs from 835.52 by less than 5 × 10⁻⁷, far inside the checker's tolerance of 10⁻⁶ relative.
- Contracts that failed on the way, and what the agent changed: `soc`, and with it `optimality`. The agent built the model in two stages, and the first covered routing only: each truck takes one path of legs and deadheads from home and back, with no charging at all. HiGHS solved that model to a plan costing 210.00 in deadhead alone, 625.52 below the known optimum, and the checker rejected it on state of charge for every one of the ten trucks (for example `soc: B001 drops to 35.000 kWh after leg T037 (ends 08:59), below min_soc_kwh 63`, while B003 fell to -22.000 kWh after T091); optimality was not assessed, and the contract suite failed `test_soc_contract` and `test_optimality_contract` (2 failed, 10 passed). The agent then added the energy layer. A truck may charge only in a half-hour slot it waits through, at a depot with that type of charger and outside its maintenance window; it receives at most the slower of truck and charger for 30 minutes; no depot has more trucks on one type of charger in a slot than it has chargers of that type; and the battery stays within its limits at every half-hour mark, starting at its initial level and ending the day at least there, with each drive's energy taken in the slot where the drive ends. With that layer the checker printed PASS at 835.52. The deadhead cost is 210.00 in both plans, so the whole difference of 625.52 is the cost of the charging that the routing-only plan left out.
