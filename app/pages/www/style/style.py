# the style arguments for the sidebar. We use position:fixed and a fixed width
SIDEBAR_STYLE = {
    "position": "fixed",
    "top": 62.5,
    "left": 0,
    "bottom": 0,
    "width": "16rem",
    "height": "100%",
    "z-index": 1,
    "overflow-x": "hidden",
    "transition": "all 0.5s",
    "padding": "0.5rem 1rem",
    "background-color": "#f8f9fa",
}

SIDEBAR_HIDEN = {
    "position": "fixed",
    "top": 62.5,
    "left": "-16rem",
    "bottom": 0,
    "width": "16rem",
    "height": "100%",
    "z-index": 1,
    "overflow-x": "hidden",
    "transition": "all 0.5s",
    "padding": "0rem 0rem",
    "background-color": "#f8f9fa",
}

CONTENT_STYLE = {
    "transition": "margin-left .5s",
    "margin-left": "18rem",
    "margin-right": "2rem",
    "padding": "2rem 1rem",
    "background-color": "#f8f9fa",
}

CONTENT_STYLE1 = {
    "transition": "margin-left .5s",
    "margin-left": "2rem",
    "margin-right": "2rem",
    "padding": "2rem 1rem",
    "background-color": "#f8f9fa",
}

BUTTON_STYLE = {
    "margin": "10px",
    "padding": "0px 10px",
}

APPLY_PENDING_STYLE = {
    **BUTTON_STYLE,
    "background-color": "#ffc107",
    "border": "2px solid #b38600",
}

DROPDOWN_NUM_STYLE = {
    "width": "100px",
    "margin-bottom": "10px",
    "padding": "0px 10px",
}

DROPDOWN_MULTI_STYLE = {
    "width": "100%",
    "margin-bottom": "10px",
    "padding": "0px 10px",
}

DROPDOWN_UNI_STYLE = {
    "width": "100%",
    "margin-bottom": "10px",
    "padding": "0px 10px",
    "font-size": "10px",
}

CHECK_BOX_STYLE = {
    "margin": "10px",
    "padding": "0px 10px",
    "font-size": "20px",
}

ALERT_STYLE = {
    "position": "fixed",
    "top": "80px",  # adjust to appear just below navbar
    "right": "20px",
    "zIndex": 1050,  # higher than most elements
    "width": "auto",
    "maxWidth": "400px",
}
