import numpy as np
import pytest
import sqlite3
from unittest.mock import patch, MagicMock
from litmap.embedder import init_db, embed_text, get_embedding, sync, DIMS


def test_init_db_creates_tables(tmp_path):
    db_path = tmp_path / "embeddings.db"
    init_db(db_path)
    import sqlite3
    conn = sqlite3.connect(db_path)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "embeddings" in tables
    assert "meta" in tables
    conn.close()


def test_embed_text_returns_float32_array(tmp_path):
    db_path = tmp_path / "embeddings.db"
    init_db(db_path)
    with patch("litmap.embedder._get_model") as mock_model:
        mock_model.return_value.encode.return_value = np.array(
            [np.ones(DIMS, dtype=np.float32)]
        )
        vec = embed_text("test sentence", db_path)
    assert vec.shape == (DIMS,)
    assert vec.dtype == np.float32


def test_get_embedding_returns_stored_vector(embeddings_db, make_vector_fn):
    vec = make_vector_fn(42)
    from tests.conftest import store_vector
    store_vector(embeddings_db, "KEY001", vec)
    result = get_embedding("KEY001", embeddings_db)
    assert result is not None
    np.testing.assert_array_almost_equal(result, vec)


def test_get_embedding_returns_none_for_missing(embeddings_db):
    result = get_embedding("NOTEXIST", embeddings_db)
    assert result is None


def test_sync_embeds_only_new_items(zotero_db, tmp_path):
    db_path = tmp_path / "embeddings.db"
    init_db(db_path)
    with patch("litmap.embedder._get_model") as mock_model:
        fake_vec = np.ones(DIMS, dtype=np.float32)
        # encode() returns a (n_texts, DIMS) array for the whole batch
        mock_model.return_value.encode.return_value = np.array([fake_vec, fake_vec, fake_vec])
        count = sync(db_path, zotero_db)
    assert count == 3  # three journalArticle items in fixture

    # second sync should embed 0 new items (encode never called)
    with patch("litmap.embedder._get_model") as mock_model:
        count2 = sync(db_path, zotero_db)
    assert count2 == 0


@pytest.fixture(scope="module")
def tiny_modernbert(tmp_path_factory):
    """A randomly initialised ModernBERT with CLS pooling, like GTE-ModernBERT but tiny."""
    import torch
    from sentence_transformers import SentenceTransformer
    from sentence_transformers.models import Pooling, Transformer
    from tokenizers import Tokenizer, models, pre_tokenizers, processors
    from transformers import ModernBertConfig, ModernBertModel, PreTrainedTokenizerFast

    words = ["[PAD]", "[UNK]", "[CLS]", "[SEP]"] + [f"w{i}" for i in range(50)]
    tok = Tokenizer(models.WordLevel({w: i for i, w in enumerate(words)}, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.post_processor = processors.TemplateProcessing(
        single="[CLS] $A [SEP]", special_tokens=[("[CLS]", 2), ("[SEP]", 3)]
    )
    path = str(tmp_path_factory.mktemp("tiny_modernbert"))
    PreTrainedTokenizerFast(
        tokenizer_object=tok, pad_token="[PAD]", unk_token="[UNK]", cls_token="[CLS]",
        sep_token="[SEP]", model_max_length=1500,
        model_input_names=["input_ids", "attention_mask"],
    ).save_pretrained(path)
    torch.manual_seed(0)
    ModernBertModel(ModernBertConfig(
        vocab_size=len(words), hidden_size=32, intermediate_size=64, num_hidden_layers=3,
        num_attention_heads=2, max_position_embeddings=1500, pad_token_id=0, bos_token_id=2,
        eos_token_id=3, cls_token_id=2, sep_token_id=3,
    )).save_pretrained(path)
    transformer = Transformer(path)
    return SentenceTransformer(modules=[transformer, Pooling(32, "cls")], device="cpu")


def test_encode_chunk_bounds_input_shapes_without_changing_vectors(tiny_modernbert):
    """MPS caches one graph per input shape forever, so chunk lengths must be bucketed."""
    from litmap.embedder import _encode_chunk

    model = tiny_modernbert
    seen = []
    hook = model[0].register_forward_pre_hook(
        lambda _m, args: seen.append(args[0]["input_ids"].shape[1])
    )
    # last length exceeds the model's 1500-token limit and must be truncated, not over-padded
    lengths = [5, 100, 254, 255, 300, 511, 700, 900, 1022, 1023, 1300, 1600]
    texts = [" ".join(f"w{(i * 7 + n) % 50}" for i in range(n)) for n in lengths]
    try:
        padded = [_encode_chunk(model, t) for t in texts]
    finally:
        hook.remove()

    assert set(seen) == {256, 512, 1024, 1500}
    for text, vec in zip(texts, padded):
        assert vec.dtype == np.float32
        expected = model.encode([text], normalize_embeddings=True, show_progress_bar=False)[0]
        np.testing.assert_allclose(vec, expected, atol=1e-5)


def test_embed_fulltext_single_uses_bucketed_encoding(tiny_modernbert, tmp_path):
    from litmap import embedder
    from litmap.zotero import Item

    item = Item(key="K", title="", abstract="", authors=[], year="", doi="",
                pdf_path=tmp_path / "x.pdf")
    seen = []
    hook = tiny_modernbert[0].register_forward_pre_hook(
        lambda _m, args: seen.append(args[0]["input_ids"].shape[1])
    )
    try:
        with patch.object(embedder, "_get_model", return_value=tiny_modernbert), \
             patch.object(embedder, "_get_tokenizer", return_value=tiny_modernbert.tokenizer), \
             patch.object(embedder, "_extract_pdf_text", return_value="w1 " * 1337):
            vec, n_tokens, n_chunks = embedder._embed_fulltext_single(item, max_tokens=600)
    finally:
        hook.remove()

    assert (n_tokens, n_chunks) == (1337, 3)
    assert seen == [1024, 1024, 256]
    assert np.linalg.norm(vec) == pytest.approx(1.0, abs=1e-5)


def _make_items(n, abstract="w1"):
    from litmap.zotero import Item
    return [Item(key=f"K{i:03d}", title="w2", abstract=abstract, authors=[], year="", doi="")
            for i in range(n)]


def test_embed_and_store_caps_long_abstracts(tiny_modernbert, tmp_path):
    """One long abstract must not blow up the padded size of its whole batch."""
    from litmap import embedder

    db_path = tmp_path / "embeddings.db"
    init_db(db_path)
    seen = []
    hook = tiny_modernbert[0].register_forward_pre_hook(
        lambda _m, args: seen.append(args[0]["input_ids"].shape[1])
    )
    before = tiny_modernbert.max_seq_length
    try:
        with patch.object(embedder, "_get_model", return_value=tiny_modernbert):
            embedder._embed_and_store(_make_items(2, abstract="w1 " * 1200), db_path)
    finally:
        hook.remove()

    assert seen == [embedder._ABSTRACT_MAX_TOKENS]
    # the full-text path shares this model and needs its original limit back
    assert tiny_modernbert.max_seq_length == before
    assert get_embedding("K001", db_path) is not None


def test_embed_and_store_keeps_finished_batches_after_crash(tmp_path):
    from litmap import embedder

    db_path = tmp_path / "embeddings.db"
    init_db(db_path)
    model = MagicMock(max_seq_length=8192)
    first_batch = np.ones((embedder._BATCH_SIZE, DIMS), dtype=np.float32)
    model.encode.side_effect = [first_batch, RuntimeError("out of memory")]
    with patch.object(embedder, "_get_model", return_value=model):
        with pytest.raises(RuntimeError, match="out of memory"):
            embedder._embed_and_store(_make_items(embedder._BATCH_SIZE + 5), db_path)

    assert len(embedder._existing_keys(db_path)) == embedder._BATCH_SIZE
    assert model.max_seq_length == 8192


@pytest.mark.parametrize("available, device", [(True, "mps"), (False, "cpu")])
def test_get_model_falls_back_to_cpu(monkeypatch, available, device):
    from litmap import embedder

    monkeypatch.setattr(embedder, "_model", None)
    with patch("torch.backends.mps.is_available", return_value=available), \
         patch("sentence_transformers.SentenceTransformer") as st:
        embedder._get_model()
    st.assert_called_once_with(embedder.MODEL_NAME, device=device)
