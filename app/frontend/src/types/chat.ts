export type ContentMode = "standard" | "unfiltered_18_plus";
export type AspectRatio = "1:1" | "16:9" | "9:16" | "4:5";
export type ImageDelivery = "url" | "inline";

export interface TrialInfo {
  tid: string;
  chats_remaining: number;
  images_remaining: number;
  chat_limit: number;
  image_limit: number;
  reset_in_seconds: number;
  trial_token?: string;
}

export interface ImageResult {
  image: string;
  delivery?: ImageDelivery;
  image_url?: string;
  image_b64?: string;
  mime?: string;
  seed: number;
  width: number;
  height: number;
  prompt: string;
  aspect_ratio: AspectRatio;
}

export interface SSEErrorPayload {
  code?: string;
  message?: string;
  request_id?: string;
  retry_after_s?: number;
  reset_in_seconds?: number;
  reason?: string;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  thinking?: string;
  thinkingOpen?: boolean;
  progress?: { value: number; max: number } | null;
  generating?: boolean;
  image?: ImageResult | null;
  error?: string | null;
  errorCode?: string | null;
}
