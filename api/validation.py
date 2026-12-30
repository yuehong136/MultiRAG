import logging


# Download nltk data
def download_nltk_data():
    import nltk

    nltk.download("wordnet", halt_on_error=False, quiet=True)
    nltk.download("punkt_tab", halt_on_error=False, quiet=True)


# download_nltk_data()
logging.info("默认已下载 wordnet、punkt_tab ~如有下载需求请进入 api/validation.py 解开注释")
