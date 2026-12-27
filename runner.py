# runner.py — minimal compatibility shim for cli.py
class RunnerManager:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.running = False

    def start(self, *args, **kwargs):
        self.running = True
        return True

    def stop(self, *args, **kwargs):
        self.running = False
        return True

    def status(self):
        return {"running": self.running}
      
