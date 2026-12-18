from typing import Optional

import numpy as np
from sklearn.preprocessing import StandardScaler
from pandas import DataFrame


def array_anynull(X: np.ndarray) -> bool:
    """
    Test is any NaN/null cells in a pandas dataframe

    Inputs
    ----------
    X: np.ndarray
        Data to be tested

    Returns
    -----

        bool, True if NaN present, False otherwise
    """
    return np.isnan(X).any()


def clr_transform(X: np.ndarray) -> np.ndarray:
    """
    Centred Log Ratio transformation.

    Parameters
    ----------
    X : np.ndarray
        Data to be transformed.

    Returns
    -----
    np.ndarray
        Transformed data.
    """
    # Copy before mutating - previously `X[X == 0.0] = np.nan` mutated the
    # caller's array in place before this validity check, so a caught
    # ValueError still left the caller holding a corrupted array.
    X = X.copy()
    X[X == 0.0] = np.nan
    if array_anynull(X):
        raise ValueError(
            "Missing values or zeros detected in data, please remove before transformation"
        )
    X = np.array(X)
    X = np.divide(X, np.sum(X, axis=1).reshape(-1, 1))  # Closure operation
    Y = np.log(X)  # Log operation
    nvars = max(X.shape[1], 1)  # if the array is empty we'd get a div-by-0 error
    G = (1 / nvars) * np.nansum(Y, axis=1)[:, np.newaxis]
    Y -= G
    return Y


def clr_transform_scale(
    df: DataFrame, cols_numeric_all, cols_numeric_clr, fit_info: Optional[dict] = None
) -> DataFrame:
    """
    Centred Log Ratio transformation.

    Parameters
    ----------
    df : DataFrame
        Data to be transformed.

    cols_numeric_all : list
        Columns to transform with StandardScaler

    cols_numeric_clr : list
        Columns to transform with CLR before StandardScaler

    fit_info : dict, optional
        Filled with the transform settings, for provenance.

    Returns
    -----
    DataFrame
        Transformed data.
    """
    df[cols_numeric_clr] = clr_transform(df[cols_numeric_clr].values)
    scaler = StandardScaler()
    df[cols_numeric_all] = scaler.fit_transform(df[cols_numeric_all].values)
    if fit_info is not None:
        fit_info["n_samples"] = len(df)
        fit_info["analytes"] = list(cols_numeric_all)
        fit_info["clr"] = {
            "columns": list(cols_numeric_clr),
            "method": "closure to row sum, natural log, minus row mean of logs",
        }
        fit_info["standard_scaler"] = scaler.get_params()
    return df
