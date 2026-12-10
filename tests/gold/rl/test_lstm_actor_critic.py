"""测试LSTM Actor-Critic模型"""
import pytest
import torch
import numpy as np
from backend.gold.ml.rl.models_lstm import LSTMActorCritic


class TestLSTMActorCritic:
    def test_init(self):
        model = LSTMActorCritic(obs_dim=30, n_actions=12, hidden_dim=64, history_len=20)
        assert model.obs_dim == 30
        assert model.history_len == 20
        # LSTM: input=30, hidden=64, layers=2
        assert model.lstm.input_size == 30
        assert model.lstm.hidden_size == 64
        assert model.lstm.num_layers == 2
        # Actor head: 64//2=32 → 12
        assert model.actor_head.in_features == 32
        assert model.actor_head.out_features == 12
        # Critic: 64//2=32 → 1
        assert model.critic_net[-1].out_features == 1

    def test_act_output_shape(self):
        model = LSTMActorCritic(obs_dim=30, n_actions=12, hidden_dim=64, history_len=20)
        obs = torch.randn(1, 30)
        action, log_prob, entropy, value = model.act(obs)
        assert action.shape == (1,)
        assert log_prob.shape == (1,)
        assert entropy.shape == (1,)
        assert value.shape == (1,)

    def test_evaluate_output_shape(self):
        model = LSTMActorCritic(obs_dim=30, n_actions=12, hidden_dim=64, history_len=20)
        obs = torch.randn(1, 20, 30)
        actions = torch.tensor([3])
        values, log_probs, entropy = model.evaluate(obs, actions)
        assert values.shape == (1,)
        assert log_probs.shape == (1,)
        assert entropy.shape == (1,)

    def test_history_window(self):
        model = LSTMActorCritic(obs_dim=4, n_actions=3, hidden_dim=16, history_len=10)
        assert len(model._obs_history) == 0

        for _ in range(5):
            obs = torch.randn(1, 4)
            model.act(obs)
        assert len(model._obs_history) == 5  # 5个obs，没到10上限

        for _ in range(10):
            obs = torch.randn(1, 4)
            model.act(obs)
        assert len(model._obs_history) == 10  # 达到上限

    def test_reset_history(self):
        model = LSTMActorCritic(obs_dim=4, n_actions=3, hidden_dim=16, history_len=10)
        for _ in range(5):
            model.act(torch.randn(1, 4))
        assert len(model._obs_history) == 5
        model.reset_history()
        assert len(model._obs_history) == 0

    def test_batch_act(self):
        model = LSTMActorCritic(obs_dim=30, n_actions=12, hidden_dim=64, history_len=20)
        # batch_size=4
        for _ in range(10):
            obs = torch.randn(4, 30)
            action, log_prob, entropy, value = model.act(obs)
            assert action.shape == (4,)
            assert value.shape == (4,)
        model.reset_history()

    def test_deterministic_vs_stochastic(self):
        torch.manual_seed(42)
        model = LSTMActorCritic(obs_dim=4, n_actions=3, hidden_dim=16, history_len=10)
        obs = torch.randn(1, 4)
        # deterministic: 应返回相同动作
        a1, _, _, _ = model.act(obs, deterministic=True)
        model.reset_history()
        a2, _, _, _ = model.act(obs, deterministic=True)
        assert a1.item() == a2.item()

    def test_ppo_training_reuses_each_observation_history(self):
        from backend.gold.ml.rl.agent import PPOAgent
        agent = PPOAgent(obs_dim=4, n_actions=3, hidden_dim=16, history_len=3,
                         model_type="lstm", batch_size=4, n_epochs=1, device="cpu")
        expected = []
        recorded = {}
        for i in range(4):
            obs = np.full(4, i, dtype=np.float32)
            action, log_prob, value = agent.get_action(obs)
            expected.append(agent.model._last_sequence.clone())
            recorded[tuple(expected[-1][0, :, 0].tolist())] = log_prob
            agent.store_transition(obs, action, 1., i == 1, value, log_prob)
            if i == 1:
                agent.reset_history()
        assert expected[2][0, :, 0].tolist() == [2, 2, 2]
        seen = []
        original = agent.model.evaluate
        def evaluate(seq, actions):
            seen.extend(seq.detach().cpu().unbind())
            result = original(seq, actions)
            for sequence, log_prob in zip(seq, result[1]):
                assert log_prob.item() == pytest.approx(recorded[tuple(sequence[:, 0].tolist())], abs=1e-6)
            return result
        agent.model.evaluate = evaluate
        history = [x.clone() for x in agent.model._obs_history]
        with pytest.raises(ValueError, match="next_obs"):
            agent.train()
        assert "error" not in agent.train(next_obs=np.full(4, 4, dtype=np.float32))
        assert all(torch.equal(a, b) for a, b in zip(history, agent.model._obs_history))
        assert len(history) == len(agent.model._obs_history)
        assert sorted(tuple(x[:, 0].tolist()) for x in seen) == sorted(
            tuple(x[0, :, 0].tolist()) for x in expected)

    def test_evaluation_clears_history_between_episodes(self):
        from backend.gold.ml.rl.agent import PPOAgent
        agent = PPOAgent(obs_dim=4, n_actions=3, hidden_dim=16, history_len=3,
                         model_type="lstm", device="cpu")
        seen = []
        original = agent.model.act
        def act(*args, **kwargs):
            seen.append(len(agent.model._obs_history))
            return original(*args, **kwargs)
        agent.model.act = act
        class Env:
            def reset(self):
                self.step_count = 0
                return np.zeros(4, dtype=np.float32)
            def step(self, action):
                self.step_count += 1
                return np.ones(4, dtype=np.float32), 0., self.step_count == 2, {}
            def get_metrics(self):
                return {"total_return_pct": 0., "sharpe_ratio": 0., "total_trades": 0}
        agent.evaluate(Env(), n_episodes=2)
        assert seen == [0, 1, 0, 1]
        assert len(agent.model._obs_history) == 0

    def test_gae_includes_final_reward_and_bootstraps_only_nonterminal(self):
        from backend.gold.ml.rl.agent import PPOAgent
        agent = PPOAgent(obs_dim=4, n_actions=3, hidden_dim=16, gamma=.9,
                         gae_lambda=.8, device="cpu")
        rewards = torch.tensor([1., 2.])
        values = torch.tensor([.5, .6])
        terminal = agent._compute_gae(rewards, values, torch.tensor([0., 1.]), next_value=10.)
        partial = agent._compute_gae(rewards, values, torch.tensor([0., 0.]), next_value=3.)
        assert terminal.tolist() == pytest.approx([1 + .9*.6 - .5 + .9*.8*1.4, 1.4])
        assert partial.tolist() == pytest.approx([1 + .9*.6 - .5 + .9*.8*4.1, 4.1])

    @pytest.mark.parametrize("model_type", ["mlp", "lstm"])
    def test_continuous_action_is_not_rounded_during_sampling_or_storage(self, model_type):
        from backend.gold.ml.rl.agent import PPOAgent
        agent = PPOAgent(obs_dim=4, n_actions=1, hidden_dim=16,
                         action_space="continuous", model_type=model_type, device="cpu")
        action, log_prob, value = agent.get_action(np.zeros(4, dtype=np.float32), deterministic=True)
        assert isinstance(action, float)
        agent.store_transition(np.zeros(4), action, 1., True, value, log_prob)
        stored = agent.buffer.to_tensors(agent.device, continuous=True)[1]
        assert stored.dtype == torch.float32
        assert stored.item() == pytest.approx(action)
        obs = torch.tensor(np.array(agent.buffer.obs), dtype=torch.float32)
        _, evaluated, _ = agent.model.evaluate(obs, stored)
        assert evaluated.item() == pytest.approx(log_prob, abs=1e-6)

    def test_reject_checkpoint_trained_under_unknown_execution_rules(self, tmp_path):
        from backend.gold.ml.rl.agent import PPOAgent, EXECUTION_CONTRACT
        agent = PPOAgent(obs_dim=4, n_actions=3, hidden_dim=16, device="cpu")
        path = tmp_path / "model.pt"
        agent.save(str(path))
        with pytest.raises(ValueError, match="成交口径"):
            agent.load(str(path))
        agent._execution_contract = EXECUTION_CONTRACT
        agent.save(str(path))
        assert agent.load(str(path)) == {}
