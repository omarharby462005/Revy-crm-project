import re


def normalize_egyptian_phone(value: str) -> str:
    number = re.sub(r"[\s().-]", "", value)
    if number.startswith("0020"):
        number = "+" + number[2:]
    elif number.startswith("20"):
        number = "+" + number
    elif number.startswith("01"):
        number = "+20" + number[1:]

    if not re.fullmatch(r"\+201[0125][0-9]{8}", number):
        raise ValueError("Expected a valid Egyptian mobile number")
    return number
