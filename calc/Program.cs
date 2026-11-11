// pp calculator sidecar for the bot, using osu!'s own difficulty/performance code.
//
// Protocol: one JSON object per line on stdin, one reply per line on stdout.
//   in:  {"id": 1, "beatmap": "/path/to/map.osu", "score": { ...osu! API v2 score... }}
//   out: {"id": 1, "star_rating": 7.99, "max_combo": 2284, "pp": 512.3,
//         "pp_fc": 600.1, "fc_acc": 98.76, "pp_max": 680.0}
//   or:  {"id": 1, "error": "..."}

using System.Collections.Concurrent;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using osu.Game.Beatmaps;
using osu.Game.Database;
using osu.Game.Online.API;
using osu.Game.Online.API.Requests.Responses;
using osu.Game.Rulesets;
using osu.Game.Rulesets.Catch;
using osu.Game.Rulesets.Difficulty;
using osu.Game.Rulesets.Mania;
using osu.Game.Rulesets.Mods;
using osu.Game.Rulesets.Osu;
using osu.Game.Rulesets.Scoring;
using osu.Game.Rulesets.Taiko;
using osu.Game.Scoring;

var stdout = Console.Out;
var writeLock = new object();
var pending = new ConcurrentBag<Task>();

string? line;
while ((line = Console.ReadLine()) != null)
{
    if (string.IsNullOrWhiteSpace(line))
        continue;

    string request = line;
    pending.Add(Task.Run(() =>
    {
        JObject reply;
        JToken? id = null;

        try
        {
            var req = JObject.Parse(request);
            id = req["id"];
            reply = Calculator.Calculate(req.Value<string>("beatmap")!, req["score"]!.ToString());
        }
        catch (Exception e)
        {
            reply = new JObject { ["error"] = $"{e.GetType().Name}: {e.Message}" };
        }

        reply["id"] = id;
        lock (writeLock)
        {
            stdout.WriteLine(reply.ToString(Formatting.None));
            stdout.Flush();
        }
    }));
}

Task.WaitAll(pending.ToArray());

static class Calculator
{
    private static Ruleset rulesetFor(int id) => id switch
    {
        0 => new OsuRuleset(),
        1 => new TaikoRuleset(),
        2 => new CatchRuleset(),
        3 => new ManiaRuleset(),
        _ => throw new ArgumentOutOfRangeException(nameof(id), $"unknown ruleset {id}"),
    };

    public static JObject Calculate(string beatmapPath, string scoreJson)
    {
        var apiScore = JsonConvert.DeserializeObject<SoloScoreInfo>(scoreJson)
                       ?? throw new ArgumentException("score is empty");
        var ruleset = rulesetFor(apiScore.RulesetID);

        var apiMods = apiScore.Mods.ToList();
        // osu! treats every stable score as played with Classic; make sure it's there
        if (apiScore.IsLegacyScore && apiMods.All(m => m.Acronym != "CL"))
            apiMods.Add(new APIMod { Acronym = "CL" });
        Mod[] mods = apiMods.Select(m => m.ToMod(ruleset)).ToArray();

        var working = new FlatWorkingBeatmap(beatmapPath);
        var difficultyCalculator = ruleset.CreateDifficultyCalculator(working);
        var performanceCalculator = ruleset.CreatePerformanceCalculator()
                                    ?? throw new InvalidOperationException("ruleset has no performance calculator");
        DifficultyAttributes attributes = difficultyCalculator.Calculate(mods);

        var score = apiScore.ToScoreInfo(mods, working.BeatmapInfo);
        score.Ruleset = ruleset.RulesetInfo;

        // Full-map judgement counts, the same way the game works them out
        var playable = working.GetPlayableBeatmap(ruleset.RulesetInfo, mods);
        var scoreProcessor = ruleset.CreateScoreProcessor();
        scoreProcessor.Mods.Value = mods;
        scoreProcessor.ApplyBeatmap(playable);
        var maxStats = scoreProcessor.MaximumStatistics;

        // As played. Fails are rated on the part of the map that was played.
        double? pp = null;
        if (score.Passed)
            pp = performanceCalculator.Calculate(score, attributes).Total;
        else
        {
            var timed = difficultyCalculator.CalculateTimed(mods);
            if (timed.Count > 0)
            {
                // timed[i] covers the map up to object i + 1 (the first object has no difficulty object)
                int index = Math.Clamp(judgedObjects(score.Statistics, apiScore.RulesetID) - 2, 0, timed.Count - 1);
                pp = performanceCalculator.Calculate(score, timed[index].Attributes).Total;
            }
        }

        // If FC: misses become the best judgement, other non-perfect judgements stay
        var fcStats = fcStatistics(score.Statistics, maxStats, apiScore.RulesetID);
        double fcAcc = StandardisedScoreMigrationTools.ComputeAccuracy(fcStats, maxStats, scoreProcessor);
        double ppFc = performanceCalculator.Calculate(hypothetical(score, fcStats, maxStats, fcAcc, attributes.MaxCombo), attributes).Total;
        double ppMax = performanceCalculator.Calculate(hypothetical(score, maxStats, maxStats, 1, attributes.MaxCombo), attributes).Total;

        return new JObject
        {
            ["star_rating"] = attributes.StarRating,
            ["max_combo"] = attributes.MaxCombo,
            ["pp"] = pp,
            ["pp_fc"] = ppFc,
            ["fc_acc"] = fcAcc * 100,
            ["pp_max"] = ppMax,
        };
    }

    private static int judgedObjects(IReadOnlyDictionary<HitResult, int> stats, int rulesetId)
    {
        HitResult[] keys = rulesetId switch
        {
            0 => [HitResult.Great, HitResult.Ok, HitResult.Meh, HitResult.Miss],
            1 => [HitResult.Great, HitResult.Ok, HitResult.Miss],
            2 => [HitResult.Great, HitResult.Miss, HitResult.LargeTickHit, HitResult.LargeTickMiss],
            _ => [HitResult.Perfect, HitResult.Great, HitResult.Good, HitResult.Ok, HitResult.Meh, HitResult.Miss],
        };
        return keys.Sum(k => stats.GetValueOrDefault(k));
    }

    private static Dictionary<HitResult, int> fcStatistics(
        IReadOnlyDictionary<HitResult, int> played, IReadOnlyDictionary<HitResult, int> max, int rulesetId)
    {
        var fc = new Dictionary<HitResult, int>(max);
        // the best basic judgement on this map (Great, or Perfect in mania)
        HitResult best = max.Keys.Where(r => r.IsBasic()).DefaultIfEmpty(HitResult.Great).Max();

        foreach (var (result, count) in played)
        {
            if (count <= 0 || max.ContainsKey(result))
                continue;

            if (result.IsBasic() && result.IsHit())
                move(best, result, count);
            else if (rulesetId == 2 && result == HitResult.SmallTickMiss)
                move(HitResult.SmallTickHit, result, count); // missed tiny droplets don't break combo
        }

        return fc;

        void move(HitResult from, HitResult to, int count)
        {
            int n = Math.Min(count, fc.GetValueOrDefault(from));
            fc[from] = fc.GetValueOrDefault(from) - n;
            fc[to] = fc.GetValueOrDefault(to) + n;
        }
    }

    private static ScoreInfo hypothetical(
        ScoreInfo played, Dictionary<HitResult, int> stats, Dictionary<HitResult, int> max, double accuracy, int combo)
    {
        var score = played.DeepClone();
        score.Statistics = stats;
        score.MaximumStatistics = max;
        score.Accuracy = accuracy;
        score.MaxCombo = combo;
        score.Passed = true;
        // a made-up score has no stable total score to estimate misses from; rate it from its statistics
        score.IsLegacyScore = false;
        score.LegacyTotalScore = null;
        return score;
    }
}
