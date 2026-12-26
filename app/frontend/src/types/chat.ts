export type ContentMode = "standard" | "unfiltered_18_plus";
export type AspectRatio = "1:1" | "16:9" | "9:16" | "4:5";

export interface TrialInfo {
  tid: string;
  chats_remaining: number;
  images_remaining: number;
  chat_limit: number;
  image_limit: number;
  reset_in_seconds: number;
}

export interface ImageResult {
  image: string;
  seed: number;
  width: number;
  height: number;
  prompt: string;
  aspect_ratio: AspectRatio;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  thinking?: string;
  thinkingOpen?: boolean;
  progress?: { value: number; max: number } | null;
  generating?: boolean;
  image?: ImageResult;
  error?: string;
}

export type SSEEventName = "session" | "thinking" | "token" | "tool_start" | "progress" | "image_complete" | "error" | "done";
