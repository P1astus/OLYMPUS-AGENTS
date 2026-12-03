# Design

- Keep the interface clean and precise. Use a monochrome base and reserve colour for state, actions, and agent identity.
- Put Today first in the agent switcher. Show live agents before coming-soon agents. Selecting an agent updates the view in place.
- Use pale lime `#c6f19d` for needs-you badges, selected Today, primary actions, progress, links, focus rings, and text selection. Use dark ink `#0d1a05` on lime fills and deep green `#3c7a10` for accent text in light mode.
- Give each live agent a soft gradient orb. Hermes is green, Athena blue, Pluto ember red, and Momus orange. Coming-soon agents use still grey orbs. Avoid violet.

## Odysseus

- Introduce the business in plain English. Explain the current workflow, the proposed steps, the owner's time, and the payment.
- Show an English translation before the Dutch or Polish original. Use the original language for the outgoing draft.
- Lead with the first-year amount if the prospect accepts, then the hourly rate and probability. Explain the probability-weighted figure alongside the ranking.
- Offer normal and deep research. During a run, show the current step, elapsed time, and research depth, with a working indicator on the agent's orb.

## System

- Use Geist for text and Geist Mono with tabular figures for times, counts, and limits.
- Follow the device's light or dark mode.
- Use ease-out `cubic-bezier(0.23,1,0.32,1)`. Views enter with a fade and a 6px rise over 260ms. Press feedback scales controls to 0.94–0.985.
- With reduced motion enabled, stop orb motion and use fades for transitions.
