"""Synthetic inputs shared by the picking tests (no real media, everything seeded)."""

from __future__ import annotations

import numpy as np

from clipstudio.analysis import action as act
from clipstudio.analysis.audio_features import AudioProfile
from tests.conftest import make_transcript

TALK = [
    "Here's the secret nobody tells you about saving money.",
    "Most people think they need a bigger salary to get rich.",
    "But the truth is your daily habits matter far more than your income.",
    "I remember when I was twenty two and I had nothing in the bank.",
    "I was spending eight dollars on coffee every single day.",
    "That adds up to almost three thousand dollars a year.",
    "So I decided to track every single purchase for one month.",
    "You should try it because it will shock you how much you waste.",
    "And that's why I tell everyone to start with tracking, not budgeting.",
    "Why do casinos always win in the end?",
    "The house edge is small but it never goes away.",
    "I watched a guy hit a jackpot of fifty thousand dollars once.",
    "He laughed so hard, haha, he nearly fell off the chair.",
    "Then he lost every single dollar of it within two hours.",
    "That's the craziest thing I have ever seen in my life.",
    "Let me tell you about the police chase in the game yesterday.",
    "We were driving at full speed down the highway at night.",
    "Oh my god the car flipped three times and exploded!",
    "No way, we survived with one percent health.",
    "That was the best mission of the whole week honestly.",
]


def talk_transcript(repeat: int = 3):
    """About ``repeat`` x 2.5 minutes of varied talk."""
    return make_transcript(TALK * repeat, wps=2.6, gap=0.5)


def audio_profile(duration: float, seed: int = 1) -> AudioProfile:
    rng = np.random.default_rng(seed)
    n = int(duration / 0.5) + 1
    db = (-24 + 3 * rng.standard_normal(n)).astype(np.float32)
    peak = np.clip(0.3 + 0.1 * rng.standard_normal(n), 0, 1).astype(np.float32)
    return AudioProfile(0.5, db, peak)


def action_curves(duration: float, bursts: list[tuple[float, float]], seed: int = 2, video: bool = True) -> act.ActionCurves:
    """Quiet baseline with loud, fast bursts (gunfire + motion + HUD flashes) inside ``bursts``."""
    rng = np.random.default_rng(seed)
    n = int(duration / act.STEP) + 1
    loud = (-30 + 2 * rng.standard_normal(n)).astype(np.float32)
    flux = (5 + rng.random(n)).astype(np.float32)
    voice = (-35 + 2 * rng.standard_normal(n)).astype(np.float32)
    motion = (4 + rng.random(n)).astype(np.float32)
    cuts = np.zeros(n, np.float32)
    hud = (0.2 * rng.random(n)).astype(np.float32)
    for a, b in bursts:
        i, j = int(a / act.STEP), int(b / act.STEP)
        loud[i:j] += 18
        flux[i:j] += 40 * rng.random(j - i)
        voice[i:j] += 14
        motion[i:j] += 30
        hud[i + 2 : i + 6] += 12
        cuts[max(0, i - 6)] = 1
    c = act.ActionCurves(act.STEP, loud, flux, voice)
    if video:
        c = c.merged(act.ActionCurves(act.STEP, motion=motion, cuts=cuts, hud=hud, mx=np.full(n, 0.5, np.float32), conc=np.ones(n, np.float32)))
    return c


TOPICS = {
    "money": "budget savings salary invest stocks interest bank credit debt mortgage",
    "casino": "slots jackpot roulette blackjack poker chips dealer spin bonus multiplier",
    "cars": "engine turbo gearbox tyres drift racing track brakes horsepower garage",
    "cooking": "recipe garlic butter oven pasta sauce onions spices kitchen flavour",
    "travel": "airport passport flight hotel beach mountains luggage tickets train island",
    "fitness": "workout squats protein cardio muscles gym stretching running weights sleep",
}


def topic_transcript(minutes: float = 60, seed: int = 4):
    """Long talk that changes topic every 4–7 minutes (so topic boundaries exist), at ~150 words/min."""
    import random

    rnd = random.Random(seed)
    names = list(TOPICS)
    sents, t, k = [], 0.0, 0
    while t < minutes * 60:
        topic = TOPICS[names[k % len(names)]].split()
        span = rnd.uniform(240, 420)
        t_end = t + span
        while t < t_end:
            n = rnd.randint(8, 14)
            words = [rnd.choice(topic) if rnd.random() < 0.45 else rnd.choice("we really think this was so very good and then maybe".split()) for _ in range(n)]
            sents.append(" ".join(words).capitalize() + ".")
            t += n / 2.6 + 0.5
        k += 1
    return make_transcript(sents, wps=2.6, gap=0.5)
