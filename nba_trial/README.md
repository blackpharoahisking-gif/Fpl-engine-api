# NBA 300-Game Trial — Frozen Model Forecaster

## Operational state

This system is designed to run in the user's **existing private GitHub repository** using `.github/workflows/nba-prospective.yml`. On initial push and every ~20 minutes afterward, it independently fetches 2026–27 NBA schedules and box scores from ESPN; it archives *completed historical boxes* separately from *prospective forecasts*. No posttip forecast is ever generated. Predictions and outcomes are write-once JSON objects committed to Git. A Git commit timestamp before tipoff is third-party evidence of provenance.

**Never count game forecasts from an earlier notebook, workbook, or ChatGPT response unless a record committed before tipoff has been independently verified.** Dec 7 provisional forecasts remain excluded. Do not reestimate model coefficients. Do not turn on numerical injury adjustments. NBA Cup championship is excluded if nonregular-season.

## Sources and data QA

- ESPN scoreboard: `https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=YYYYMMDD`.
- ESPN game summary: `https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event=ID`.
- Require exactly two opponent team totals; each team's complete FG/3PT/FT FGA/FGA etc, OREB/DREB/TO; at least five individual player stat lines per side; match final scores in the independent summary header against the scoreboard.
- Validate completeness of ALL prior final games indexed since Oct 20, 2026, and prior-history coverage of all 30 clubs with at least eight games each. If a required source fails or game is missing, **fail closed**. Sources are unofficial ESPN public endpoints and may change without notice.
- Each immutable historical game box contains source URL, capture timestamp, ESPN summary SHA-256, IDs, teams, final score, stats. At forecast capture, record entire history game IDs and SHA-256 in hash-anchored snapshot.
- The pipeline uses only pretip historical boxes with `fetched_at <= forecast capture` and game tipoff < forecast tipoff. Historical games without archived pretip forecasts are **never** scored.

## Fixed feature definitions

Metric computation is a **preregistered implementation convention** because original workbook does not specify all denominator and opponent-adjustment details. These definitions should be audited against the original historical model construction before treating the 300-game sample as perfectly comparable:

- `eFG=(FGM+0.5*3PM)/FGA`, `TOV_rate=TOV/(FGA+0.44*FTA+TOV)`, `ORB_rate=OREB/(OREB+opp_DREB)`, `DREB_rate=DREB/(DREB+opp_OREB)`, `FTA_rate=FTA/FGA`, opponent counterparts use opponent box totals.
- Aggregate games through sum of numerator and denominator; season scores normalize eight team rates across all 30 teams with population z-scores, apply the eight frozen signed coefficients, then `clip(5+2*weighted_z / pop_std(weighted_z),0,10)`.
- Recency profile uses half-life of 10 **team games**, with weight `2^(-age_in_games/10)`, age=0 newest. Normalize factor rates across all 30 teams exactly as season score.
- Net points /100 per observed game: 100*(points for - points against)/average(possessions for, possessions against); possessions = FGA - OREB + TOV + 0.44*FTA. Venue correction subtracts 1.25 for home observations, adds 1.25 for away. Opponent adjustment solves 10 deterministic iterations of `rating_team = n/(n+8) * mean(venue_corrected_net100 + opponent_rating)`, recenters league at zero each iteration. Model slopes never refitted.
- Shot interaction exactly as preregistered, with 3PA/FGA league rate weighted by team FGA; opponent 3PA allowed rate from opponent attempted threes / FGA against.
- Three home win probabilities use frozen logits V2 `(0.07250, 0.78995)`, V3 Recency `(0.07451, 0.30834, 0.51456)`, V3 Shot `(0.07156, 0.44626, 0.63627, 0.03400)`. Numerical injury penalty OFF.

## Source, storage, status

- `nba_trial/data/boxes/{game_id}.json` immutable completed historical game team box and source hash.
- `nba_trial/data/forecasts/{game_id}.json` **write once** before tipoff, all three probabilities and input provenance.
- `nba_trial/data/outcomes/{game_id}.json` **write once** when independently verified results appear.
- `nba_trial/data/schedule-index.json` mutable known fixture index, only for data QA.
- `nba_trial/data/reports/latest.md` latest status; at 50,100,200,300 scored games immutable milestone snapshots appear.
- Failure to fetch inputs must not create fabricated predictions. Only 300 unique eligible completed regular-season NBA games count, chosen in tipoff order, with immutable earlier forecasts and verified final scores.
- Model evaluation: predicted winner threshold p(home)>=.5; accuracy, Brier mean((p-y)^2), logloss mean(-y log p-(1-y) log(1-p)), 10 decile calibration bins, paired V3 minus V2 differences per metric, with 2,000 seeded paired-bootstrap 95% intervals for n>=20 and differing-winner-pick counts. No values reported until n>0.

**Important:** This is a functioning design only when a successful GitHub Actions run confirms that ESPN source retrieval works and a pretip forecast has actually been committed. Tests validate calculation logic, not remote API availability. Check the Actions tab and `nba_trial/data/reports/latest.md` for health before trusting live operations.