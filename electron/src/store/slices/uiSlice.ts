import { createSlice, PayloadAction } from '@reduxjs/toolkit';
import { isMarketEnabled } from '../../config/marketFlags';

export type AppMarket = 'CN' | 'US' | 'HK' | 'CRYPTO' | 'FUTURES' | 'CUSTOM';

export interface UIState {
  theme: 'light' | 'dark';
  sidebarOpen: boolean;
  notifications: any[];
  tradingMode: 'real' | 'simulation';
  currentMarket: AppMarket;
  multiMarketEnabled: boolean;
}

export const MARKET_PREF_KEY = 'qm:current_market';
export const MULTI_MARKET_PREF_KEY = 'qm:multi_market_enabled';

const savedMultiMarket = localStorage.getItem(MULTI_MARKET_PREF_KEY);
const initialMultiMarketEnabled = savedMultiMarket === null ? true : savedMultiMarket !== 'false';

// 仅保留模拟交易：实盘入口已在前端移除（HeaderBar / RealTradingPage），默认值必须与
// 产品口径一致为 simulation。历史 localStorage 可能残留 'real'，这里不再读取——否则
// 首帧会先用 real 发一次请求，与随后的模式纠正形成竞态，表现为仪表盘首次打开金额为 0
// （配合 useFundData 的请求序号保护）。
const initialTradingMode: 'real' | 'simulation' = 'simulation';

const savedMarket = localStorage.getItem(MARKET_PREF_KEY);
const validMarkets: AppMarket[] = (['CN', 'US', 'HK', 'CRYPTO', 'FUTURES', 'CUSTOM'] as AppMarket[]).filter((m) => isMarketEnabled(m));
const initialMarket: AppMarket =
  initialMultiMarketEnabled && validMarkets.includes(savedMarket as AppMarket) ? (savedMarket as AppMarket) : 'CN';

const initialState: UIState = {
  theme: 'light',
  sidebarOpen: true,
  notifications: [],
  tradingMode: initialTradingMode,
  currentMarket: initialMarket,
  multiMarketEnabled: initialMultiMarketEnabled,
};

const uiSlice = createSlice({
  name: 'ui',
  initialState,
  reducers: {
    setTheme: (state, action: PayloadAction<'light' | 'dark'>) => {
      state.theme = action.payload;
    },
    toggleSidebar: (state) => {
      state.sidebarOpen = !state.sidebarOpen;
    },
    addNotification: (state, action: PayloadAction<any>) => {
      state.notifications.push(action.payload);
    },
    removeNotification: (state, action: PayloadAction<string>) => {
      state.notifications = state.notifications.filter(n => n.id !== action.payload);
    },
    setTradingMode: (state, action: PayloadAction<'real' | 'simulation'>) => {
      state.tradingMode = action.payload;
    },
    setMarket: (state, action: PayloadAction<AppMarket>) => {
      const market = state.multiMarketEnabled && isMarketEnabled(action.payload) ? action.payload : 'CN';
      state.currentMarket = market;
      localStorage.setItem(MARKET_PREF_KEY, market);
    },
    setMultiMarketEnabled: (state, action: PayloadAction<boolean>) => {
      const enabled = Boolean(action.payload);
      state.multiMarketEnabled = enabled;
      localStorage.setItem(MULTI_MARKET_PREF_KEY, enabled ? 'true' : 'false');
      if (!enabled && state.currentMarket !== 'CN') {
        state.currentMarket = 'CN';
        localStorage.setItem(MARKET_PREF_KEY, 'CN');
      }
    },
  },
});

export const {
  setTheme,
  toggleSidebar,
  addNotification,
  removeNotification,
  setTradingMode,
  setMarket,
  setMultiMarketEnabled,
} = uiSlice.actions;

// Selectors
export const selectCurrentMarket = (state: { ui: UIState }) => state.ui.currentMarket;
export const selectTradingMode = (state: { ui: UIState }) => state.ui.tradingMode;
export const selectMultiMarketEnabled = (state: { ui: UIState }) => state.ui.multiMarketEnabled;

export default uiSlice.reducer;
