"""Windows session boundaries discard posture state before accepting more work."""
from tests.test_windows_hardware import AGENT, HostFixture


class SessionResetTests(HostFixture):
    def test_qualification_loss_resets_once_after_pipe_disconnect(self):
        self.engine.set_mode('tent')
        self.engine.tick()
        initial = self.engine.state.generation
        self.host.disconnected(AGENT)
        self.active = False
        self.host.tick()

        state = self.engine.state
        self.assertGreater(state.generation, initial)
        self.assertEqual(state.manual, 'auto')
        self.assertEqual(state.target.mode, 'unavailable')
        self.assertIsNone(self.engine.session_owner)
        self.host.tick()
        self.assertEqual(self.engine.state.generation, state.generation)
