"""What each rule of the trainer rests on (docs/TRAINER.md).

A plan is built by rules, and a rule is either what a source says or a choice of ours.
Both are written down here and nowhere else, so that the two can be told apart: a rule
names the sources it rests on, and says in words what part of it no source gives.

Every source was read on the day it carries, from the page it names, and `read_as` says
how much of it that was. A summary is somebody else's account of a publication, and is
marked as one. None of this has been reviewed by a person qualified to do so.
"""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

READ_ON = date(2026, 12, 25)


class ReadAs(StrEnum):
    FULL_TEXT = "full_text"
    ABSTRACT = "abstract"
    # Somebody else's account of the publication: its publisher's page, a press
    # release, a lecturer's notes.
    SUMMARY = "summary"


@dataclass(frozen=True, slots=True)
class Source:
    citation: str
    url: str
    # What it says, in our words, and only what the rules use.
    says: str
    read_as: ReadAs
    read_on: date = READ_ON


@dataclass(frozen=True, slots=True)
class Rule:
    # What the plan does.
    does: str
    sources: tuple[str, ...] = ()
    # The part of it that no source gives, in words. Empty if the sources give all of it.
    ours: str = ""


SOURCES: dict[str, Source] = {
    "acsm_2026": Source(
        citation=(
            "American College of Sports Medicine (2026). Position stand on resistance"
            " training for healthy adults: an overview of 137 systematic reviews."
            " Medicine & Science in Sports & Exercise."
        ),
        url="https://acsm.org/resistance-training-guidelines-update-2026/",
        says=(
            "Train every major muscle group at least twice a week. About 10 sets per"
            " muscle group a week for size, 2 to 3 sets per exercise for strength, with"
            " heavy loads (about 80% of 1RM) for strength. Training to failure is not"
            " required. Consistency and a programme that fits the person matter most."
        ),
        read_as=ReadAs.SUMMARY,
    ),
    "pelland_2024": Source(
        citation=(
            "Pelland, J., Remmert, J., Robinson, Z., Hinson, S., & Zourdos, M. (2024). The"
            " resistance training dose-response: meta-regressions exploring the effects of"
            " weekly volume and frequency on muscle hypertrophy and strength gain."
            " SportRxiv preprint."
        ),
        url="https://sportrxiv.org/index.php/server/preprint/view/460",
        says=(
            "67 studies. Size and strength rise with weekly sets, with diminishing"
            " returns, more so for strength. With volume equal, how often a muscle is"
            " trained hardly changes size and helps strength a little. Counting an"
            " indirect set as half a set fitted the data best."
        ),
        read_as=ReadAs.ABSTRACT,
    ),
    "robinson_2023": Source(
        citation=(
            "Robinson, Z. P., Pelland, J. C., Remmert, J. F., Refalo, M. C., Jukic, I.,"
            " Steele, J., & Zourdos, M. C. (2023). Exploring the dose-response relationship"
            " between estimated resistance training proximity to failure, strength gain,"
            " and muscle hypertrophy: a series of meta-regressions. SportRxiv preprint,"
            " since published."
        ),
        url="https://sportrxiv.org/index.php/server/preprint/view/295",
        says=(
            "Muscle size rose as sets ended closer to failure. Strength showed no such"
            " relation. The authors call the analysis exploratory."
        ),
        read_as=ReadAs.ABSTRACT,
    ),
    "schoenfeld_2021": Source(
        citation=(
            "Schoenfeld, B. J., Grgic, J., Van Every, D. W., & Plotkin, D. L. (2021)."
            " Loading recommendations for muscle strength, hypertrophy, and local"
            " endurance: a re-examination of the repetition continuum. Sports, 9(2), 32."
            " https://doi.org/10.3390/sports9020032"
        ),
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC7927075/",
        says=(
            "Muscle grows alike across a wide range of loads, from about 30% of 1RM, if"
            " sets are taken close to failure. Maximal strength is best served by heavy"
            " loads."
        ),
        read_as=ReadAs.FULL_TEXT,
    ),
    "singer_2024": Source(
        citation=(
            "Singer, A., Wolf, M., Generoso, L., et al. (2024). Give it a rest: a"
            " systematic review with Bayesian meta-analysis on the effect of inter-set"
            " rest interval duration on muscle hypertrophy. Frontiers in Sports and Active"
            " Living, 6. https://doi.org/10.3389/fspor.2024.1429789"
        ),
        url="https://www.frontiersin.org/articles/10.3389/fspor.2024.1429789/full",
        says=(
            "Nine studies. Resting more than 60 seconds between sets gives a small"
            " benefit for size, and beyond 90 seconds no further difference shows."
        ),
        read_as=ReadAs.FULL_TEXT,
    ),
    "acsm_2009": Source(
        citation=(
            "American College of Sports Medicine (2009). Position stand: progression"
            " models in resistance training for healthy adults. Medicine & Science in"
            " Sports & Exercise."
        ),
        url="https://sfu.ca/~ryand/kin343/ACSMresistance.pdf",
        says=(
            "Raise the load by 2 to 10% once one to two repetitions over the target can"
            " be done in two sessions running, the smaller raise for small muscles. Rest"
            " at least 2 to 3 minutes on heavy core lifts and 1 to 2 on assistance work."
        ),
        read_as=ReadAs.FULL_TEXT,
    ),
    "coleman_2024": Source(
        citation=(
            "Coleman, M., Burke, R., Augustin, F., et al. (2024). Gaining more from doing"
            " less? The effects of a one-week deload period during supervised resistance"
            " training on muscular adaptations. PeerJ, 12, e16777."
            " https://doi.org/10.7717/peerj.16777"
        ),
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC10809978/",
        says=(
            "39 trained adults, 9 weeks. A week with no training at the midpoint did not"
            " help size, power or endurance, and lower-body strength gained a little"
            " less. It tested a week of no training, not a week of less."
        ),
        read_as=ReadAs.FULL_TEXT,
    ),
    "who_2020": Source(
        citation=(
            "World Health Organization 2020 guidelines on physical activity and sedentary"
            " behaviour (2020). British Journal of Sports Medicine, 54(24), 1451."
        ),
        url="https://bjsm.bmj.com/content/54/24/1451",
        says=(
            "Adults: 150 to 300 minutes of moderate aerobic activity a week, or 75 to 150"
            " of vigorous, or a mix, and muscle strengthening on 2 or more days. Moderate"
            " activity is usually a 5 or 6 on a scale of perceived exertion from 0 to 10,"
            " vigorous a 7 or 8. Bouts of any length count: the earlier minimum of 10"
            " minutes was removed."
        ),
        read_as=ReadAs.FULL_TEXT,
        # Read again for how effort is told and for the length of a bout.
        read_on=date(2026, 12, 27),
    ),
    "garber_2011": Source(
        citation=(
            "Garber, C. E., Blissmer, B., Deschenes, M. R., et al. (2011). Quantity and"
            " quality of exercise for developing and maintaining cardiorespiratory,"
            " musculoskeletal, and neuromotor fitness in apparently healthy adults."
            " Medicine & Science in Sports & Exercise, 43(7), 1334."
        ),
        url="https://www.unm.edu/~lkravitz/Article%20folder/ACSMGuidelinesUNM.pdf",
        says=(
            "Moderate aerobic work on 5 days a week or more, 30 to 60 minutes each. Raise"
            " its duration, frequency and intensity gradually; no figure is given. Stretch 2"
            " to 3 days a week or more, holding 10 to 30 seconds, 60 seconds in all per"
            " muscle group. Agility, balance and coordination work 2 to 3 days a week; the"
            " best dose is not known."
        ),
        read_as=ReadAs.SUMMARY,
        # Read again for how often and how long.
        read_on=date(2027, 1, 1),
    ),
    "milanovic_2015": Source(
        citation=(
            "Milanovic, Z., Sporis, G., & Weston, M. (2015). Effectiveness of"
            " high-intensity interval training (HIT) and continuous endurance training"
            " for VO2max improvements: a systematic review and meta-analysis of controlled"
            " trials. Sports Medicine, 45, 1469-1481."
            " https://doi.org/10.1007/s40279-015-0365-0"
        ),
        url="https://link.springer.com/10.1007/s40279-015-0365-0",
        says=(
            "28 trials. Continuous training and interval training both raise VO2max, and"
            " intervals by a little more, about 1.2 mL/kg/min."
        ),
        read_as=ReadAs.ABSTRACT,
    ),
    "frandsen_2025": Source(
        citation=(
            "Frandsen, J. S. B., et al., Nielsen, R. O. (2025). How much running"
            " is too much? Identifying high-risk running sessions in a 5200-person cohort"
            " study. British Journal of Sports Medicine, 59(17), e109380."
            " https://doi.org/10.1136/bjsports-2024-109380"
        ),
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC12421110",
        says=(
            "5,205 runners. One run more than 10% longer than the longest of the last 30"
            " days raised the rate of overuse injury (1.64 times for 10 to 30% over)."
            " Week-to-week changes in distance did not predict injury."
        ),
        read_as=ReadAs.FULL_TEXT,
    ),
    "schumann_2022": Source(
        citation=(
            "Schumann, M., Feuerbacher, J. F., Sunkeler, M., et al. (2022). Compatibility"
            " of concurrent aerobic and strength training for skeletal muscle size and"
            " function: an updated systematic review and meta-analysis. Sports Medicine,"
            " 52, 601-612."
        ),
        url=(
            "https://researchonline.jcu.edu.au/71546/1/"
            "Schumann2021_Article_CompatibilityOfConcurrentAerob.pdf"
        ),
        says=(
            "43 studies. Adding aerobic training to strength training did not reduce"
            " maximal strength or size, whatever its kind and however often. It reduced"
            " explosive strength when both were done in one session, and not when they were"
            " 3 hours or more apart."
        ),
        read_as=ReadAs.FULL_TEXT,
        read_on=date(2027, 1, 1),
    ),
    "petre_2021": Source(
        citation=(
            "Petré, H., Hemmingsson, E., Rosdahl, H., & Psilander, N. (2021). Development of"
            " maximal dynamic strength during concurrent resistance and endurance training"
            " in untrained, moderately trained, and trained individuals: a systematic review"
            " and meta-analysis. Sports Medicine, 51(5), 991-1010."
            " https://doi.org/10.1007/s40279-021-01426-9"
        ),
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC8053170",
        says=(
            "27 studies, 750 people. Endurance training took a little from the strength of"
            " the legs in trained people, and only when it was done within 20 minutes of the"
            " lifting, not when the two were more than 2 hours apart. In people who were"
            " untrained or moderately trained no difference was found either way. Its"
            " authors say that the result for one session leans on a single study."
        ),
        read_as=ReadAs.FULL_TEXT,
        read_on=date(2027, 1, 1),
    ),
    "huiberts_2024": Source(
        citation=(
            "Huiberts, R. O., Wüst, R. C. I., & van der Zwaard, S. (2024). Concurrent"
            " strength and endurance training: a systematic review and meta-analysis on the"
            " impact of sex and training status. Sports Medicine, 54(2), 485-503."
            " https://doi.org/10.1007/s40279-023-01943-9"
        ),
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC10933151",
        says=(
            "59 studies, 1,346 people. Training both gave men a smaller gain in the strength"
            " of the legs than strength training alone, and women no smaller a gain. It took"
            " nothing from the strength of the upper body. There was too little on muscle"
            " size to say."
        ),
        read_as=ReadAs.FULL_TEXT,
        read_on=date(2027, 1, 1),
    ),
    "lundberg_2022": Source(
        citation=(
            "Lundberg, T. R., Feuerbacher, J. F., Sünkeler, M., & Schumann, M. (2022). The"
            " effects of concurrent aerobic and strength training on muscle fiber"
            " hypertrophy: a systematic review and meta-analysis. Sports Medicine, 52(10),"
            " 2391-2403. https://doi.org/10.1007/s40279-022-01688-x"
        ),
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC9474354",
        says=(
            "15 studies, 300 people. Muscle fibres grew a little less with aerobic training"
            " added. In the three studies that used running the slow fibres grew clearly"
            " less, and in the twelve that used cycling they did not. Its authors ask for"
            " caution with a result that rests on three studies."
        ),
        read_as=ReadAs.FULL_TEXT,
        read_on=date(2027, 1, 1),
    ),
    "cdc_2025": Source(
        citation=(
            "Centers for Disease Control and Prevention (2025). How to measure physical"
            " activity intensity. Reviewed on 4 December 2025."
        ),
        url="https://www.cdc.gov/physical-activity-basics/measuring/",
        says=(
            "At a moderate effort a person can talk and cannot sing, and it is a 5 or 6 on a"
            " scale from 0 to 10. Brisk walking and cycling on the flat under 10 miles an"
            " hour are given as moderate, and jogging or running as vigorous."
        ),
        read_as=ReadAs.FULL_TEXT,
        read_on=date(2027, 1, 1),
    ),
    "ingram_2025": Source(
        citation=(
            "Ingram, L. A., Tomkinson, G. R., d'Unienville, N. M. A., et al. (2025)."
            " Optimising the dose of static stretching to improve flexibility: a"
            " systematic review, meta-analysis and multivariate meta-regression. Sports"
            " Medicine, 55(3), 597-617."
        ),
        url=(
            "https://unisa.edu.au/media-centre/Releases/2024/improving-flexibility-isnt-"
            "that-much-of-a-stretch--all-it-takes-is-eight-minutes-per-week"
        ),
        says=(
            "188 studies. Gains in flexibility level off at about 3 minutes of static"
            " stretching per muscle in a session and 8 minutes a week. How hard the"
            " stretch is and how the minutes are spread over the week make no difference."
        ),
        read_as=ReadAs.SUMMARY,
    ),
    "alizadeh_2023": Source(
        citation=(
            "Alizadeh, S., Daneshjoo, A., Zahiri, A., et al. (2023). Resistance training"
            " induces improvements in range of motion: a systematic review and"
            " meta-analysis. Sports Medicine, 53(3), 707-722."
            " https://doi.org/10.1007/s40279-022-01804-x"
        ),
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC9935664",
        says=(
            "55 studies. Resistance training with external load improves range of motion"
            " as much as stretching does."
        ),
        read_as=ReadAs.FULL_TEXT,
    ),
    "yang_2018": Source(
        citation=(
            "Yang, Y., Bay, P. B., Wang, Y. R., Huang, J., Teo, H. W. J., & Goh, J. (2018)."
            " Effects of consecutive versus non-consecutive days of resistance training on"
            " strength, body composition, and red blood cells. Frontiers in Physiology, 9,"
            " 725. https://doi.org/10.3389/fphys.2018.00725"
        ),
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC6015912",
        says=(
            "30 recreationally active men, twelve weeks, three sessions a week of the"
            " same five exercises, with about 24 hours between sessions or with 48 to 72."
            " Strength and lean mass rose alike in both groups."
        ),
        read_as=ReadAs.FULL_TEXT,
        read_on=date(2026, 12, 26),
    ),
    "zaroni_2019": Source(
        citation=(
            "Zaroni, R. S., Brigatto, F. A., Schoenfeld, B. J., Braz, T. V., Benvenutti,"
            " J. C., Germano, M. D., Marchetti, P. H., Aoki, M. S., & Lopes, C. R. (2019)."
            " High resistance-training frequency enhances muscle thickness in"
            " resistance-trained men. Journal of Strength and Conditioning Research,"
            " 33(Suppl 1), S140-S151."
        ),
        url="https://pesquisa.bvsalud.org/bvsdip/resource/pt/mdl-31260419",
        says=(
            "18 well-trained men, eight weeks. Training every muscle group five days a"
            " week gave the same strength as training each once a week, and more muscle"
            " thickness in two of the three muscles measured."
        ),
        read_as=ReadAs.ABSTRACT,
        read_on=date(2026, 12, 26),
    ),
    "ramos_campo_2024": Source(
        citation=(
            "Ramos-Campo, D. J., Benito-Peinado, P. J., Andreu-Caravaca, L., Rojo-Tirado,"
            " M. A., & Rubio-Arias, J. A. (2024). Efficacy of split versus full-body"
            " resistance training on strength and muscle growth: a systematic review with"
            " meta-analysis. Journal of Strength and Conditioning Research, 38(7),"
            " 1330-1340. https://doi.org/10.1519/JSC.0000000000004774"
        ),
        url="https://pubmed.ncbi.nlm.nih.gov/38595233/",
        says=(
            "14 studies, 392 people. With weekly volume equal, a routine split by body"
            " part and a full body routine gave the same strength and the same muscle"
            " growth."
        ),
        read_as=ReadAs.ABSTRACT,
        read_on=date(2026, 12, 26),
    ),
    "saeterbakken_2022": Source(
        citation=(
            "Saeterbakken, A. H., Stien, N., Andersen, V., Scott, S., Cumming, K. T.,"
            " Behm, D. G., Granacher, U., & Prieske, O. (2022). The effects of trunk"
            " muscle training on physical fitness and sport-specific performance in young"
            " and adult athletes: a systematic review and meta-analysis. Sports Medicine,"
            " 52(7), 1599-1622. https://doi.org/10.1007/s40279-021-01637-0"
        ),
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC9213339",
        says=(
            "31 controlled trials, 693 athletes. Exercises for the front, the back and"
            " the sides of the trunk, added to their usual training, improved sprinting,"
            " changes of direction and performance in their sport moderately, and"
            " strength and power a little. Lifts for the whole body were not counted as"
            " trunk training."
        ),
        read_as=ReadAs.FULL_TEXT,
        read_on=date(2026, 12, 26),
    ),
    "oliva_lozano_2020": Source(
        citation=(
            "Oliva-Lozano, J. M., & Muyor, J. M. (2020). Core muscle activity during"
            " physical fitness exercises: a systematic review. International Journal of"
            " Environmental Research and Public Health, 17(12), 4306."
            " https://doi.org/10.3390/ijerph17124306"
        ),
        url="https://pmc.ncbi.nlm.nih.gov/articles/PMC7345922",
        says=(
            "67 studies of muscle activity. The rectus abdominis, the external oblique"
            " and the erector spinae were most active in free-weight lifts, the internal"
            " oblique in exercises that hold the trunk still, and the multifidus in"
            " traditional trunk exercises."
        ),
        read_as=ReadAs.ABSTRACT,
        read_on=date(2026, 12, 26),
    ),
}

RULES: dict[str, Rule] = {
    "frequency": Rule(
        does="Each major muscle group is trained at least twice in a cycle where the"
        " number of sessions allows it, and the routine is chosen for that.",
        sources=("acsm_2026", "pelland_2024"),
        ours="A cycle of work and days off stands in for the week the sources speak of.",
    ),
    "volume": Rule(
        does="A week starts near 10 sets for each major muscle group and rises slowly to"
        " a ceiling. A set that trains a muscle indirectly counts as half.",
        sources=("acsm_2026", "pelland_2024"),
        ours="How fast it rises, the ceiling, the lower start for a beginner, and the"
        " smaller share for calves and trunk.",
    ),
    "load": Rule(
        does="For size, a wide range of repetitions. For strength, few repetitions with"
        " heavy loads on the main lifts.",
        sources=("schoenfeld_2021", "acsm_2026"),
        ours="The exact ranges, given as repetitions because nobody is asked to test a maximum.",
    ),
    "effort": Rule(
        does="Sets end one to three repetitions short of failure, and never at it.",
        sources=("robinson_2023", "acsm_2026"),
        ours="Further from failure on the main lifts and for a beginner, for the sake"
        " of technique.",
    ),
    "rest": Rule(
        does="Two and a half to three minutes of rest on the main lifts and a minute and"
        " a half on the rest.",
        sources=("acsm_2009", "singer_2024"),
    ),
    "progression": Rule(
        does="The load goes up by 2 to 10% once the top of the range is reached on every"
        " set in two sessions running, the smaller step for small muscles.",
        sources=("acsm_2009",),
        ours="Reading 'one to two repetitions over the target' as every set at the top"
        " of a range, and the step within 2 to 10%.",
    ),
    "no_deload": Rule(
        does="No week of full rest is planned. Less is done when he says he is worn out"
        " or something hurts.",
        sources=("coleman_2024",),
        ours="Doing less on his word. The source tested a planned week of nothing.",
    ),
    "cardio_target": Rule(
        does="Aerobic work rises toward 150 minutes of moderate effort a week, a vigorous"
        " minute counting as two.",
        sources=("who_2020",),
    ),
    "cardio_progression": Rule(
        does="Weekly aerobic minutes rise by a tenth from what he does now, after each"
        " cycle in which he did them.",
        sources=("garber_2011",),
        ours="The tenth, and where somebody who does none begins. The source says"
        " gradually and gives no figure.",
    ),
    "aerobic_cycles": Rule(
        does="A cycle counts as one he did his aerobic work in when he reported at least"
        " three quarters of the minutes the plan had in it, on whichever days. After one"
        " that does not count the minutes stay as they were: they never go down for it."
        " After ninety days with none reported they start again from where he began.",
        sources=(),
        ours="All of it. The source of the rise says gradually, and not what to do when a"
        " week is missed.",
    ),
    "longest_run": Rule(
        does="No run is more than 10% longer than his longest of the last 30 days.",
        sources=("frandsen_2025",),
    ),
    "intervals": Rule(
        does="Most aerobic work is steady and moderate, with one session of intervals"
        " once there is a base.",
        sources=("milanovic_2015",),
        ours="How large a base, and the shape of the intervals.",
    ),
    "aerobic_effort": Rule(
        does="Aerobic work is asked for at a moderate effort, told to him as 5 or 6 out"
        " of 10 of how hard it feels and, on a day of its own, as being able to talk and"
        " not to sing. A block of any length counts toward the week.",
        sources=("who_2020", "cdc_2025"),
    ),
    "aerobic_days": Rule(
        does="A day with no lifting is a day of rest until he says how many aerobic minutes"
        " he can do on one. Then the aerobic work goes there first, on as many days as can"
        " have 20 minutes each, and what they do not hold follows the lifting. One day in"
        " seven is left with nothing, and one of every cycle at least. The days are the ones"
        " that leave the fewest days running with something to do, and then the ones longest"
        " after the last lifting.",
        sources=("petre_2021", "schumann_2022", "garber_2011"),
        ours="That those days go first is ours. What the sources found against one session"
        " for both is for trained people and for explosive strength: for the rest it made no"
        " difference. The 20 minutes, under the 30 the source gives because he starts from"
        " little, the day of rest, and which days they are, are ours too.",
    ),
    "aerobic_ways": Rule(
        does="He chooses how he does his aerobic work, and the ways that ask the most of a"
        " part that hurts are not offered. Walking briskly and cycling are named first and"
        " running last.",
        sources=("cdc_2025", "lundberg_2022"),
        ours="Which way is left out for which sore part is a cautious list of ours, and so is"
        " telling somebody who has not run in a month to take turns with walking. Running"
        " goes last because the source gives it as vigorous, and because of three studies"
        " that are few.",
    ),
    "session_share": Rule(
        does="A quarter of the minutes of a session is kept for what follows the"
        " lifting, or less where the aerobic work will never need all of it. Stretching"
        " takes at most a quarter of that, and aerobic work has the"
        " rest. A session too short to give a quarter up is all lifting, and no aerobic"
        " block is shorter than 5 minutes. Where the lifting cannot be cut to its share,"
        " what follows gives way to it. He can say how many aerobic minutes he wants in a"
        " session instead, and then the lifting gives them up, down to the least a session"
        " needs.",
        sources=(),
        ours="All of it. No source says how a session should be divided.",
    ),
    "concurrent": Rule(
        does="Aerobic work is not put in the same session as jumps and agility. With"
        " strength it may share a session, after the lifting.",
        sources=("schumann_2022", "petre_2021", "huiberts_2024", "lundberg_2022"),
        ours="Lifting first when the two share a session. The sources do not agree on what"
        " aerobic work takes from the lifting: nothing from strength or size in the first, a"
        " little from the legs of trained people in the second and of men in the third, and"
        " a little from the size of the fibres in the fourth. It is planned all the same,"
        " because what is advised for health asks for both.",
    ),
    "stretching": Rule(
        does="Static stretching rises to 8 minutes a week for each muscle that needs it,"
        " at most 3 in one session, in holds of 30 seconds, without pain. A muscle needs"
        " it when he says it is tight, and no other is stretched.",
        sources=("ingram_2025", "garber_2011"),
        ours="Where it starts and how fast it rises, and that he is the one who says"
        " which muscles need it.",
    ),
    "full_range": Rule(
        does="Lifts are done through their full range, and the stretching is kept short.",
        sources=("alizadeh_2023",),
    ),
    "agility": Rule(
        does="Jumps and changes of direction twice a cycle, at the start of a session,"
        " rising slowly in number.",
        sources=("garber_2011",),
        ours="All of the dose. The source says the best one is not known, and the"
        " evidence in adults who do not compete is thin.",
    ),
    "spacing": Rule(
        does="Sessions are spread over the cycle as evenly as his days allow. Where they"
        " fall on days running the routine is the one he would have anyway, each day"
        " led by another movement, and the plan says so.",
        sources=("yang_2018", "zaroni_2019", "ramos_campo_2024"),
        ours="Spreading the sessions evenly and leading each day with another movement"
        " are ours. The studies of training on days running lasted eight to twelve"
        " weeks, and none was of four days on and four off.",
    ),
    "moved_session": Rule(
        does="A session he misses goes, once he says yes, to the day within a week of its"
        " own with the most rest on both sides. The trainer never offers a day that would"
        " leave more days running than his plan has, or than three where it has fewer. He"
        " can name another day, up to that session's next turn.",
        sources=("yang_2018",),
        ours="The choice of the day and the week are ours. Three days running are what the"
        " study trained on, every week and with the whole body. It did not try a session"
        " that was moved for once.",
    ),
    "smallest_step": Rule(
        does="The least that is added to a load is 2.5 kg on a barbell or a cable, 2 kg"
        " on a dumbbell, 4 kg on a kettlebell and 5 kg on a machine.",
        sources=(),
        ours="All of it. Gyms differ, so the load he reports next time is what counts.",
    ),
    "cycles_trained": Rule(
        does="The weekly sets rise with the cycles he trained in, and not with the"
        " calendar: a cycle counts when he reported sets on at least two of its days.",
        sources=(),
        ours="All of it.",
    ),
    "balance": Rule(
        does="No muscle group is left under its aim while another is over it: sets are"
        " taken where they are least missed and given where they are most. A muscle"
        " group counts as under its aim when it is more than half a set short.",
        sources=("pelland_2024",),
        ours="The source gives the counting, an indirect set as half a set. The"
        " levelling, and the half set, are ours.",
    ),
    "focus": Rule(
        does="A muscle group he asks to bring up is aimed at more sets a week than the"
        " others, for as long as he asks, and gets them first when time is short.",
        sources=("pelland_2024",),
        ours="The source says that more weekly sets bring more growth, each one less"
        " than the last. How many more, four, and two groups at most, are ours.",
    ),
    "trunk": Rule(
        does="The trunk is trained in two ways in every cycle: moved against a load,"
        " and held still against one that would bend it, tip it or turn it.",
        sources=("saeterbakken_2022", "oliva_lozano_2020"),
        ours="Which exercises, and their order, are ours. The trials were of athletes"
        " and measured performance, not how the trunk looks.",
    ),
    "fits_the_person": Rule(
        does="The plan is fitted to his cycle and to the minutes he has, and what does"
        " not fit is left out and said, not squeezed in.",
        sources=("acsm_2026",),
    ),
}


def rule(key: str) -> Rule:
    """A rule by its name. A name that is not here is a bug in whoever asked."""
    return RULES[key]
