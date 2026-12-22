"""Greece's public holidays, for the working day a reminder falls on. Computed here rather than with the `holidays`
package, which shipped a new release every few weeks for every country."""

from datetime import date, timedelta


def orthodox_easter(year):
    """Meeus's Julian algorithm, moved to the Gregorian calendar (13 days, 1900-2099)."""
    a, b, c = year % 4, year % 7, year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month, day = divmod(d + e + 114, 31)
    return date(year, month, day + 1) + timedelta(days=13)


def public_holidays(years):
    days = set()
    for year in years:
        easter = orthodox_easter(year)
        found = {
            date(year, 1, 1),
            date(year, 1, 6),
            date(year, 3, 25),
            date(year, 8, 15),
            date(year, 10, 28),
            date(year, 12, 25),
            date(year, 12, 26),
        }
        found |= {
            easter + timedelta(days=n) for n in (-48, -2, 1, 50)
        }  # Clean Monday, Good Friday, Easter and Whit Monday
        may_day = date(year, 5, 1)
        if year == 2024:
            found.add(date(2024, 5, 7))  # moved by decision: 1 May fell in Holy Week
        else:
            found.add(may_day)
            # Since 2017 a May Day on Easter Monday is also kept on the Tuesday, and one at a weekend on the next
            # working day.
            if year >= 2017 and (may_day == easter + timedelta(days=1) or may_day.weekday() >= 5):
                moved = may_day + timedelta(days=1)
                while moved.weekday() >= 5 or moved in found:
                    moved += timedelta(days=1)
                found.add(moved)
        days |= found
    return days
