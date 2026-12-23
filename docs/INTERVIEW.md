# Ten interview questions about this project

**1. What does the platform do, in one breath?**
It gives a new model to a few users first and compares it with the old model on the same requests. Then it promotes the new model or takes it back, with no person involved. The loop is `Controller.tick` in `src/canary/controller.py`; the rules are `decide` in `src/canary/policy.py`.

**2. Why ask both models for every request? That doubles the work.**
Because both models then answer the same customer. Most answers are equal and cancel out, so only the disagreements matter and far fewer labels are needed than with two separate groups. The price is about twice the model calls, only while a release is running. See `Gateway._ask_both` in `src/canary/gateway.py`.

**3. What is wrong with an ordinary significance test here?**
The controller looks at the data every second. An ordinary test promises 5% mistakes for *one* look. Stopping at the first "significant" look gives a bad model many chances to get lucky: about 36% were promoted in the simulation, against about 1.4% with the rule used here. See `scripts/simulate.py` and `reports/simulation.json`.

**4. How does your rule survive constant looking?**
Think of a gambler with 1 coin who bets that the new model is acceptable. If it is not, every bet is unfair to them, so the chance of *ever* reaching 20 coins is at most 1 in 20. We promote only at 20 coins. It is a one-sided test: it limits wrong promotions, not wrong refusals. This is called an e-process; it is one short function in `src/canary/stats.py`.

**5. What exactly does "acceptable" mean?**
Not "better". It means: at most 0.01 more cost per decision than the old model, where a missed default costs 1 and a false alarm 0.25. A model that is exactly as good may therefore be promoted. The margin is a business choice and sits in `Policy` in `src/canary/policy.py`.

**6. The bad model has the higher accuracy. How can it be bad?**
v3 uses the usual cutoff of 0.5, so it rarely warns about anybody. Most customers pay, so it is often right, but it misses the expensive cases. Accuracy goes from 0.6019 to 0.8041 while cost goes from 0.149 to 0.1817. See `reports/offline.json`.

**7. What happens to users when the new model crashes?**
The old model was asked at the same time, so the gateway returns its answer and marks it `fallback`. A user can wait up to the 1-second model timeout first. After more than 5 extra errors in the last 200 requests the controller rolls back. A canary that fails only now and then is caught by a second check over the whole release. The proof kills the model under load (`Proof.watch` in `scripts/proof.py`).

**8. What if the controller or the database dies in the middle of a release?**
The controller raises a counter in the database after each round. When a gateway sees no new value for 15 seconds, it stops using the new model on its own, because nobody could stop a bad one. See `Gateway._live_rollout`; the test is `test_canary_is_dropped_when_nobody_is_watching_it`.

**9. Can two controllers make conflicting decisions?**
No. A decision is only stored if the release is still running and still in the stage that was read. The second writer changes zero rows and does nothing. The database also refuses a second running release, and the gateway's database user may not change releases at all. See `Store.apply` in `src/canary/store.py`; the test is `test_second_controller_with_an_old_view_changes_nothing`.

**10. What went wrong while building it, and what would you do next?**
The first test on Kubernetes sent more traffic than the small cluster could carry, and healthy models were rolled back for being slow. The latency rule looked at only 200 requests, about two seconds, so one short pause ended a release. Now it looks at 1000, and the gateway asks the two models in random order so that neither is always second. A later review found that any prediction client could also send outcomes, and so push its own favourite model through. Outcomes now need their own key. Next I would add alert rules, delete old comparisons on a schedule, and test on a real cloud cluster: the Terraform code in `deploy/terraform` has been checked but never applied.
