"""Employee sequence for the Benefit Summary (2026 Version) -- Export Excel
(Version 2). Employees are listed in exactly this order; names are written
as the office writes them ("First M. Last, Jr.") and matched to employee
records by surname + first name (see match_sequence). Edit this list to
change the order: add, remove or move names as needed.
"""
import re
import unicodedata

VERSION_2_SEQUENCE = [
    "Fernan R. Paul Tan",
    "Pamela M. Dolina",
    "May Ruth C. Gernale",
    "Jinuard S. Asis",
    "Winefredo E. Goles, Jr.",
    "Hector B. de Veyra",
    "Betty G. Go",
    "Helen I. Nadera",
    "April Ariane M. Bacsal",
    "Venjie S. Mater",
    "Apple B. Unay",
    "Tyron Jan G. Albao",
    "Quiterio M. Doyola, Jr.",
    "Ruchell M. Beros",
    "Winston A. Garduce",
    "Winnard Christian E. Sical",
    "Hilario M. Hayag",
    "Karen M. Ventulan",
    "Alma M. Virtudes",
    "Margarette S. Faller",
    "Bernadette D. Margate",
    "Peter Joven Y. De Oño",
    "Vincent Eusebio G. Veloso",
    "Joan K. Negado",
    "Nelson S. Go",
    "Eileen N. Arceño",
    "Ellen Luz L. De la Peña",
    "Elli Resti A. de Paz",
    "Mark Anthony C. Marquez",
    "Daisen B. Asiseo",
    "Marvin C. Brasileño",
    "Genevieve R. Apilar",
    "Joseph Jovannie L. Sorila",
    "Myra U. Lumagbas",
    "Jose Alberto T. Beros",
    "Jan Michael A. Yu",
    "Joey E. Montubig",
    "Adelaida V. Padrigano",
    "Rosemarie B. Boleche",
    "Yves Henry O. Barril",
    "Rosemarie C. Gerones",
    "Susanette P. Sañagan",
    "Jhun Aradel O. Mendoza",
    "Victor Jericho L. Suyom",
    "Rowena E. Villegas",
    "Nica Andreiane L. Villarin",
    "Jocelyn T. Torregosa",
    "Ruby A. Aspa",
    "Jeffrey L. Requiez",
    "Jonathan C. Tonido",
    "Melchor A. Cormero, Jr.",
    "Rommel S. Escobar",
    "Esteban M. Batula",
    "Freddie R. Cabero",
    "Henry C. Briton",
    "Ben Albert A. Decen",
    "Joy C. Varona",
    "Roel M. Pedrosa",
    "Bryn Ives N. Asiseo",
    "Carino G. Abgao, Jr.",
    "Ponciano B. Cular, Jr.",
    "Rex David D. Sampere",
    "Jerson M. Mandreza",
    "Gerardo Q. Soyosa, Jr.",
    "Louie C. Malpas",
    "Igmedio A. Lagunzad, Jr.",
    "Mark Gil G. Natan",
    "Nolan M. Cervantes",
    "Arthur E. Custodio",
    "Percival R. Dableo",
    "Fernando Ian T. Barregon",
    "Ricardo O. De la Peña",
    "Alfredo S. Hermosilla III",
    "Christian E. Hilvano",
    "Raul V. Aragon",
    "Ronaldo E. Corillo",
    "Gerwin B. Gular",
    "Erwin T. Manlapas",
    "Rony Q. Olino",
    "Jude C. Palencia",
    "Sall Marie S. Jadloc",
    "Lito M. Villalino",
    "Ariel R. Balbuena",
    "Norwin F. Barbosa",
    "Rogelio P. Morada",
    "Eduard D. de Paz",
    "Lucito C. Cabanganan, Jr.",
    "Jerwin R. Arminde",
    "Kim Joson A. Asis",
    "Errol Fred P. Lelis",
    "Ronnie T. Solis",
    "Marlon L. Pilola",
    "Stephen N. Gata",
    "Ronie Jim R. Marga",
    "Robert V. Ontimare, Jr.",
    "Romeo C. Peñeda C.",
    "Josecar A. Ornopia",
    "Rommel C. de la Rama",
    "Anthony B. Opana",
    "Rico C. Noblejas",
    "Jayson D. de la Cruz",
    "Rosalito C. Pedrosa",
    "Joel A. Arceño",
    "Leo D. Montaño",
    "Cidy S. Remulta",
    "Felmark R. Romero",
    "Dionel U. Pastores",
    "Sandy G. Rosario",
    "Ranulfo Rolando G. Villas",
    "Ferdinand C. Yangao",
    "Edgardo C. Dazo",
    "Kenneth S. Cuevas",
    "Ruben R. Guevarra",
    "Mar Cris A. Rosario",
    "Fritzi Ryan B. De Leon",
    "Gilbert P. Rollo",
    "Robert B. Marcos",
    "Jenny V. Longjas",
    "Anne Patrice E. Dabuet",
    "Justin A. Bacsal",
    "Karelle Faye L. Ramirez",
    "Brian Jan P. Zamoras",
    "Christian Klint M. Labadia",
    "Erlindo M. Villarin, Jr.",
    "Rommel P. Moron",
    "Ma. Asela B. Sible",
    "Elecito R. Hembra",
    "Clifchard A. Leuterio",
    "Atilano O. Odtuhan, Jr.",
    "Greg C. Advincula",
    "Joshua P. Villero",
    "Gerardo M. Espinosa",
    "Jovert F. Cipres",
    "Rodelito J. Calceta",
    "Dennis L. Villamora",
    "Karl Sydney Enrico A. Loyola",
    "Elma M. Ladipe",
    "Mark Angelo M. Cachero",
    "Aris Joy Y. Bacho",
    "Neil D. Bobares",
    "Joe Diele A. Villegas",
    "Rodneil R. Autriz",
    "Caesar Trint P. Cabosura",
    "Robert P. Calamaya",
    "Jayvee M. Calvadores",
]

_SUFFIXES = {"JR", "SR", "II", "III", "IV", "V"}


def _tokens(text):
    """Upper-case words with accents and punctuation removed (Arceño ->
    ARCENO), dropping single-letter initials and Jr./Sr./III suffixes."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).upper()
    words = re.findall(r"[A-Z]+", text)
    return [w for w in words if len(w) > 1 and w not in _SUFFIXES]


def match_sequence(employees, sequence=VERSION_2_SEQUENCE):
    """Matches each name in `sequence` to at most one employee: every word
    of the employee's surname must appear in the name, plus the first word
    of their first name; among several candidates the closest overlap
    wins. Returns (ordered_employees, unmatched_names, unlisted_employees)
    -- ordered_employees follows `sequence`; unlisted_employees are on file
    but not in the sequence."""
    pool = list(employees)
    ordered, unmatched = [], []
    for name in sequence:
        name_tokens = set(_tokens(name))
        best, best_score = None, 0
        for e in pool:
            surname = _tokens(e.surname)
            first = _tokens(e.first_name)
            if not surname or not first:
                continue
            if all(t in name_tokens for t in surname) and first[0] in name_tokens:
                score = len(name_tokens & (set(surname) | set(first)))
                if score > best_score:
                    best, best_score = e, score
        if best is None:
            unmatched.append(name)
        else:
            ordered.append(best)
            pool.remove(best)
    return ordered, unmatched, pool
