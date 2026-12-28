"""Local diagnostic: test H5 search for popular titles.

Run from project root:
    PYTHONPATH=. python diag_h5_search.py
"""
import asyncio
import time
from moviebox.client import MovieBoxClient
from moviebox.parser import MovieBoxParser

TITLES = [
    ("The Matrix", True),
    ("Inception", True),
    ("Avengers: Endgame", True),
    ("The Dark Knight", True),
    ("Interstellar", True),
    ("The Odyssey", True),
    ("Oppenheimer", True),
    ("Dune: Part Two", True),
    ("Joker", True),
    ("Parasite", True),
    ("Breaking Bad", False),
    ("Game of Thrones", False),
    ("Stranger Things", False),
    ("The Last of Us", False),
    ("Re: Zero - Starting Life in Another World", False),
    ("Attack on Titan", False),
    ("Money Heist", False),
    ("The Boys", False),
    ("House of the Dragon", False),
    ("Wednesday", False),
    ("Pulp Fiction", True),
    ("Fight Club", True),
    ("Forrest Gump", True),
    ("The Godfather", True),
    ("Goodfellas", True),
    ("The Shawshank Redemption", True),
    ("Gladiator", True),
    ("The Prestige", True),
    ("Whiplash", True),
    ("La La Land", True),
    ("Chernobyl", False),
    ("The Witcher", False),
    ("Peaky Blinders", False),
    ("Dark", False),
    ("Narcos", False),
    ("Vikings", False),
    ("The Mandalorian", False),
    ("Loki", False),
    ("Squid Game", False),
    ("The Silence of the Lambs", True),
    ("Se7en", True),
    ("The Usual Suspects", True),
    ("Memento", True),
    ("The Departed", True),
    ("No Country for Old Men", True),
    ("There Will Be Blood", True),
    ("The Social Network", True),
    ("Zodiac", True),
    ("Prisoners", True),
    ("Sicario", True),
    ("Arrival", True),
    ("Blade Runner 2049", True),
    ("Dune", True),
    ("The Northman", True),
    ("The Lighthouse", True),
    ("Hereditary", True),
    ("Midsommar", True),
    ("Get Out", True),
    ("Us", True),
    ("A Quiet Place", True),
    ("It", True),
    ("The Conjuring", True),
    ("Insidious", True),
    ("The Ring", True),
    ("Saw", True),
    ("Hostel", True),
    ("The Texas Chainsaw Massacre", True),
    ("Halloween", True),
    ("A Nightmare on Elm Street", True),
    ("Friday the 13th", True),
    ("Scream", True),
    ("I Know What You Did Last Summer", True),
    ("The Sixth Sense", True),
    ("Signs", True),
    ("Unbreakable", True),
    ("Split", True),
    ("Glass", True),
    ("Old", True),
    ("The Village", True),
    ("Lady in the Water", True),
    ("The Happening", True),
    ("After Earth", True),
    ("The Last Airbender", True),
    ("Avatar: The Way of Water", True),
    ("Star Wars: A New Hope", True),
    ("The Empire Strikes Back", True),
    ("Return of the Jedi", True),
    ("The Phantom Menace", True),
    ("Attack of the Clones", True),
    ("Revenge of the Sith", True),
    ("The Force Awakens", True),
    ("The Last Jedi", True),
    ("The Rise of Skywalker", True),
    ("Rogue One", True),
    ("Solo", True),
    ("Andor", False),
    ("Obi-Wan Kenobi", False),
    ("The Book of Boba Fett", False),
    ("Ahsoka", False),
    ("House of Cards", False),
    ("Billions", False),
    ("Yellowstone", False),
    ("1883", False),
    ("1923", False),
    ("Tulsa King", False),
    ("Mayor of Kingstown", False),
    ("Landman", False),
    ("The Terminal List", False),
    ("Reacher", False),
    ("Jack Ryan", False),
    ("Gen V", False),
    ("Invincible", False),
    ("The Walking Dead", False),
    ("Fear the Walking Dead", False),
    ("Fallout", False),
    ("Halo", False),
]


async def test_one(parser, title, is_movie):
    t0 = time.time()
    try:
        await asyncio.sleep(1.0)
        res = await parser.search(title, is_movie, page=1, per_page=8)
        dt = time.time() - t0
        n = len(res.items)
        status = "OK" if n > 0 else "EMPTY"
        return {"title": title, "is_movie": is_movie, "status": status,
                "results": n, "time": round(dt, 2), "error": None}
    except Exception as e:
        dt = time.time() - t0
        return {"title": title, "is_movie": is_movie, "status": "FAIL",
                "results": 0, "time": round(dt, 2), "error": str(e)}


async def main():
    client = MovieBoxClient()
    await client.start()
    parser = MovieBoxParser(client)

    rows = []
    for title, is_movie in TITLES:
        r = await test_one(parser, title, is_movie)
        rows.append(r)
        print(f"{r['status']:5} | {r['title'][:32]:32} | results={r['results']:2} | {r['time']:5}s | {r['error'] or ''}")

    await client.close()

    total = len(rows)
    fails = [r for r in rows if r["status"] == "FAIL"]
    empties = [r for r in rows if r["status"] == "EMPTY"]
    oks = [r for r in rows if r["status"] == "OK"]
    print("\n=== SUMMARY ===")
    print(f"Total: {total}  OK: {len(oks)}  EMPTY: {len(empties)}  FAIL: {len(fails)}")
    print(f"Failure rate (FAIL): {len(fails)/total*100:.1f}%")
    print(f"Empty rate: {len(empties)/total*100:.1f}%")

    # Patterns
    print("\n=== FAILURES ===")
    for r in fails:
        print(f"  {r['title']} ({'movie' if r['is_movie'] else 'series'}) -> {r['error']}")

    print("\n=== EMPTIES ===")
    for r in empties:
        print(f"  {r['title']} ({'movie' if r['is_movie'] else 'series'})")

    # By type
    movie_fails = [r for r in fails if r["is_movie"]]
    series_fails = [r for r in fails if not r["is_movie"]]
    print(f"\nMovie failures: {len(movie_fails)}/{sum(1 for r in rows if r['is_movie'])}")
    print(f"Series failures: {len(series_fails)}/{sum(1 for r in rows if not r['is_movie'])}")

    # Avg time
    avg = sum(r["time"] for r in rows) / total
    print(f"\nAvg response time: {avg:.2f}s")


if __name__ == "__main__":
    asyncio.run(main())
