"""Clip-selection funnel: index → structure → propose → rank → (Claude judges) → boundaries → verify → learn.

Stages 1–4 and 6–8 run locally and use no AI tokens. Stage 5 is Claude Desktop, reached through the
stateless connector in ``clipstudio/connector``. With the ``picker`` setting on "rules" (the default)
the existing pipeline is unchanged; the funnel only records candidates for learning ("shadow logging").
"""
