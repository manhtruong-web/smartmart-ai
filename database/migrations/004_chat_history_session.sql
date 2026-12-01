/*
   Add the browser session key to existing installations without changing
   existing conversation or message rows. Content and ToolResultJson are
   already NVARCHAR(MAX), so structured responses need no lossy conversion.
*/
IF OBJECT_ID(N'dbo.AI_Conversation', N'U') IS NOT NULL
   AND COL_LENGTH(N'dbo.AI_Conversation', N'SessionKey') IS NULL
BEGIN
    ALTER TABLE dbo.AI_Conversation
        ADD SessionKey NVARCHAR(150) NULL;
END;
GO
