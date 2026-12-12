import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

import torch
from huggingface_hub import snapshot_download
from mlx_lm import load, stream_generate
from mlx_lm.sample_utils import make_sampler
from sentence_transformers import SentenceTransformer

cfg = json.loads(Path("config.json").read_text())
torch.set_num_threads(3)
encoder = SentenceTransformer(cfg["encoder"], revision=cfg["encoder_revision"], device="cpu")
model, tokenizer = load(snapshot_download(cfg["model"], revision=cfg["revision"]))
generation = Lock()
encoding = Lock()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(cfg["model"]).encode())

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(200)
        self.end_headers()
        if self.path == "/embed":
            with encoding:
                vectors = encoder.encode(data, normalize_embeddings=True)
            self.wfile.write(json.dumps(vectors.tolist()).encode())
            return
        with generation:
            prompt = tokenizer.apply_chat_template(data, add_generation_prompt=True, tokenize=False)
            try:
                for part in stream_generate(model, tokenizer, prompt, max_tokens=cfg["max_tokens"],
                                            sampler=make_sampler(temp=cfg["temperature"])):
                    event = dict(text=part.text, inputs=part.prompt_tokens,
                                 outputs=part.generation_tokens, finish=part.finish_reason)
                    self.wfile.write((json.dumps(event) + "\n").encode())
            except (BrokenPipeError, ConnectionResetError):
                return


ThreadingHTTPServer(("127.0.0.1", 8765), Handler).serve_forever()
