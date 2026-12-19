# -*- coding: utf-8 -*-
from os import getenv
from typing import List
from loguru import logger


def getenv_or_action(
    env_name: str, *, action: str = "raise", default: str = None
) -> str:
    """Get an environment variable or raise an exception.

    Lê só `os.environ`. O `.env` local chega lá por `src/config/loader.py`.

    Args:
        env_name (str): The name of the environment variable.
        action (str, optional): The action to take if the environment variable is not set.
            Defaults to "raise".
        default (str, optional): The default value to return if the environment variable is not set.
            Defaults to None.

    Raises:
        ValueError: If the action is not one of "raise", "warn", or "ignore".

    Returns:
        str: The value of the environment variable, or the default value if the environment variable
            is not set.
    """
    if action not in ["raise", "warn", "ignore"]:
        raise ValueError("action must be one of 'raise', 'warn', or 'ignore'")

    value = getenv(env_name)
    if value is None:
        value = default

    # Sem valor nem default, aplica a ação especificada
    if value is None:
        if action == "raise":
            raise EnvironmentError(f"Environment variable {env_name} is not set.")
        elif action == "warn":
            logger.warning(f"Warning: Environment variable {env_name} is not set.")
    return value


def getenv_list_or_action(
    env_name: str, *, action: str = "raise", default: str = None
) -> List[str]:
    """Get an environment variable or raise an exception.

    Args:
        env_name (str): The name of the environment variable.
        action (str, optional): The action to take if the environment variable is not set.
            Defaults to "raise".
        default (str, optional): The default value to return if the environment variable is not set.
            Defaults to None.

    Raises:
        ValueError: If the action is not one of "raise", "warn", or "ignore".

    Returns:
        str: The value of the environment variable, or the default value if the environment variable
            is not set.
    """
    value = getenv_or_action(env_name, action=action, default=default)
    if value is not None:
        if isinstance(value, str):
            return value.split(",")
        elif isinstance(value, list):
            return value
        else:
            raise TypeError("value must be a string or a list")
    return []


def mask_string(string: str, *, mask: str = "*") -> str:
    """This function masks a string with a given mask.
    It will show a few first and last characters of the string, and mask the rest.
    The number of characters shown is the length of the string divided by 4, rounded down.

    Args:
        string (str): The string to be masked.
        mask (str, optional): The mask to use. Defaults to "*".

    Returns:
        str: The masked string.
    """
    length = len(string)
    number_of_characters_to_show = int(length / 4)
    if number_of_characters_to_show % 2 == 0:
        number_of_starting_characters_to_show = int(number_of_characters_to_show / 2)
        number_of_ending_characters_to_show = number_of_starting_characters_to_show
    else:
        number_of_starting_characters_to_show = int(number_of_characters_to_show / 2)
        number_of_ending_characters_to_show = number_of_starting_characters_to_show + 1
    first_characters = string[:number_of_starting_characters_to_show]
    last_characters = string[-number_of_ending_characters_to_show:]
    return f"{first_characters}{mask * (length - number_of_characters_to_show * 2)}{last_characters}"  # noqa
